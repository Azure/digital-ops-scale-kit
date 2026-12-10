# Dot-sourcing or Invoke-Expression would run the installer in the caller's scope and change that
# session, so both are refused before anything binds or changes. Code from Invoke-Expression has no file.
if ($MyInvocation.InvocationName -eq '.' -or -not {}.File) {
    throw 'Run siteops-bootstrap.ps1 in its own process with powershell.exe -NoProfile -ExecutionPolicy Bypass -File, not by dot-sourcing it or through Invoke-Expression.'
}
# The options bind here, in this script's scope, through the call at the end of the file. Each binds
# only by its name, so a value left over, such as one Windows PowerShell -File separates from a
# switch, or an option the script does not declare, is refused rather than taken by another option.
function Install-SiteOps {
[CmdletBinding(PositionalBinding = $false)]
param(
    [string]$Release,
    [string]$ContentRelease,
    [string]$SourceCommit,
    [string]$Repository = 'Azure/digital-ops-scale-kit',
    [string]$SourceRef = 'refs/heads/main',
    [ValidateSet('release.yaml', 'ci.yaml')][string]$Caller = 'release.yaml',
    [string]$EnrollSource,
    [switch]$Replace,
    [switch]$Yes,
    [switch]$DryRun,
    [switch]$NoModifyPath
)
$ErrorActionPreference = 'Stop'
function Fail([string]$Message) { throw "Site Ops installation failed: $Message" }
function Stage([string]$Message) { Write-Host "Site Ops installation: $Message" }
# Windows PowerShell reads ACLs through FileSystemInfo; PowerShell 7 uses the .NET extension class.
function Read-NodeAcl([string]$Path, [switch]$Directory) {
    $node = if ($Directory) { [IO.DirectoryInfo]::new($Path) } else { [IO.FileInfo]::new($Path) }
    if ($PSVersionTable.PSEdition -eq 'Core') { return [IO.FileSystemAclExtensions]::GetAccessControl($node) }
    return $node.GetAccessControl()
}

function Get-SelectionKey([string]$SelectedRelease, [string]$Commit, [string]$Ref, [string]$Workflow) {
    $identity = (@($Repository, $SelectedRelease, $Commit, $Ref, $Workflow) -join [char]0) + [char]0
    $hasher = [Security.Cryptography.SHA256]::Create()
    try {
        return [BitConverter]::ToString(
            $hasher.ComputeHash([Text.Encoding]::UTF8.GetBytes($identity))
        ).Replace('-', '').ToLowerInvariant()
    } finally { $hasher.Dispose() }
}
function Verify-ReleaseAsset([string]$Subject, [string]$Commit, [string]$Ref, [string]$Workflow, [string]$SignerWorkflow) {
    $signer = "https://github.com/$Repository/.github/workflows/$SignerWorkflow@$Ref"
    $builder = "https://github.com/$Repository/.github/workflows/$Workflow@$Ref"
    $lines = [Collections.Generic.List[string]]::new()
    $bytes = 0
    # Site Ops runs gh as an internal verifier, so gh records no telemetry or device identifier.
    Invoke-Tool -Set @{ GH_TELEMETRY = 'false' } {
        $ErrorActionPreference = 'Continue'
        & $gh attestation verify $Subject --bundle "$Subject.attestation.jsonl" `
            --repo $Repository --cert-identity $signer --source-ref $Ref `
            --source-digest $Commit --signer-digest $Commit `
            --cert-oidc-issuer https://token.actions.githubusercontent.com `
            --predicate-type https://slsa.dev/provenance/v1 --hostname github.com `
            --digest-alg sha256 --format json 2>$null
    } | ForEach-Object {
        $bytes += [Text.Encoding]::UTF8.GetByteCount($_) + 1
        if ($bytes -gt 8388608) { Fail 'Verification evidence exceeds its byte limit.' }
        $lines.Add($_)
    }
    $verifyExit = $LASTEXITCODE
    if ($verifyExit -ne 0 -or $lines.Count -eq 0) {
        Fail 'The selected asset provenance could not be verified.'
    }
    $results = @((($lines -join "`n") | ConvertFrom-Json))
    if ($results.Count -lt 1 -or $results.Count -gt 128) {
        Fail 'Verification evidence has an unsupported result count.'
    }
    $expected = @{
        subjectAlternativeName = $signer
        issuer = 'https://token.actions.githubusercontent.com'
        sourceRepositoryURI = "https://github.com/$Repository"
        sourceRepositoryDigest = $Commit
        sourceRepositoryRef = $Ref
        buildSignerDigest = $Commit
        buildConfigURI = $builder
        buildConfigDigest = $Commit
        runnerEnvironment = 'self-hosted'
    }
    foreach ($result in $results) {
        $verification = $result.verificationResult
        $certificate = $verification.signature.certificate
        if ($verification -isnot [pscustomobject] -or
            $certificate -isnot [pscustomobject] -or
            $verification.mediaType -isnot [string] -or
            -not [string]::Equals($verification.mediaType,
                'application/vnd.dev.sigstore.verificationresult+json;version=0.1', [StringComparison]::Ordinal)) {
            Fail 'The verified observation format is unsupported.'
        }
        foreach ($key in $expected.Keys) {
            $value = $certificate.PSObject.Properties[$key].Value
            if ($value -isnot [string] -or
                -not [string]::Equals($value, $expected[$key], [StringComparison]::Ordinal)) {
                Fail 'The verified certificate does not match the selected release.'
            }
        }
    }
}
function Find-SourceCommit([string]$Subject, [string]$SignerWorkflow) {
    $signer = "https://github.com/$Repository/.github/workflows/$SignerWorkflow@$SourceRef"
    $builder = "https://github.com/$Repository/.github/workflows/$Caller@$SourceRef"
    $lines = [Collections.Generic.List[string]]::new()
    $bytes = 0
    Invoke-Tool -Set @{ GH_TELEMETRY = 'false' } {
        $ErrorActionPreference = 'Continue'
        $global:LASTEXITCODE = 1
        & $gh attestation verify $Subject --bundle "$Subject.attestation.jsonl" `
            --repo $Repository --cert-identity $signer --source-ref $SourceRef `
            --cert-oidc-issuer https://token.actions.githubusercontent.com `
            --predicate-type https://slsa.dev/provenance/v1 --hostname github.com `
            --digest-alg sha256 --format json 2>$null
    } | ForEach-Object {
        $bytes += [Text.Encoding]::UTF8.GetByteCount($_) + 1
        if ($bytes -gt 8388608) { Fail 'The source commit could not be discovered from verified evidence.' }
        $lines.Add($_)
    }
    $verifyExit = $LASTEXITCODE
    if ($verifyExit -ne 0) { Fail 'The source discovery provenance could not be verified.' }
    try {
        if (-not ($lines -join "`n").TrimStart().StartsWith('[', [StringComparison]::Ordinal)) {
            Fail 'The source commit could not be discovered from verified evidence.'
        }
        $results = @((($lines -join "`n") | ConvertFrom-Json -ErrorAction Stop))
    } catch {
        Fail 'The source commit could not be discovered from verified evidence.'
    }
    if ($results.Count -lt 1 -or $results.Count -gt 128) {
        Fail 'The source commit could not be discovered from verified evidence.'
    }
    $commit = $results[0].verificationResult.signature.certificate.sourceRepositoryDigest
    if ($commit -isnot [string] -or $commit -cnotmatch '\A[0-9a-f]{40}\z') {
        Fail 'The source commit could not be discovered from verified evidence.'
    }
    $expected = @{
        subjectAlternativeName = $signer
        issuer = 'https://token.actions.githubusercontent.com'
        sourceRepositoryURI = "https://github.com/$Repository"
        sourceRepositoryDigest = $commit
        sourceRepositoryRef = $SourceRef
        buildSignerDigest = $commit
        buildConfigURI = $builder
        buildConfigDigest = $commit
        runnerEnvironment = 'self-hosted'
    }
    foreach ($result in $results) {
        $verification = $result.verificationResult
        $certificate = $verification.signature.certificate
        if ($verification -isnot [pscustomobject] -or $certificate -isnot [pscustomobject] -or
            $verification.mediaType -isnot [string] -or -not [string]::Equals($verification.mediaType,
                'application/vnd.dev.sigstore.verificationresult+json;version=0.1', [StringComparison]::Ordinal)) {
            Fail 'The source commit could not be discovered from verified evidence.'
        }
        foreach ($key in $expected.Keys) {
            $value = $certificate.PSObject.Properties[$key].Value
            if ($value -isnot [string] -or
                -not [string]::Equals($value, $expected[$key], [StringComparison]::Ordinal)) {
                Fail 'The source commit could not be discovered from verified evidence.'
            }
        }
    }
    return $commit
}
function Select-LocalDiscoveryEvidence([string]$Subject) {
    if (-not $PSCommandPath) { return $null }
    $directory = Split-Path -Parent $PSCommandPath
    if (-not $directory) { return $null }
    # Enumerate names without following the asset, including a dangling reparse point.
    try {
        $present = @([IO.Directory]::EnumerateFileSystemEntries($directory) | Where-Object {
            $name = [IO.Path]::GetFileName($_)
            [string]::Equals($name, $Subject, [StringComparison]::OrdinalIgnoreCase) -or
                [string]::Equals($name, "$Subject.attestation.jsonl", [StringComparison]::OrdinalIgnoreCase)
        })
    } catch {
        Fail 'The source discovery asset or proof is unavailable or oversized.'
    }
    if ($present.Count -eq 0) { return $null }
    try { Require-PrivateExecutablePath $PSCommandPath $PSCommandPath } catch {
        Fail 'The bootstrap script must use a trusted file location for source discovery.'
    }
    $path = Join-Path $directory $Subject
    foreach ($asset in @($path, "$path.attestation.jsonl")) {
        $item = Get-Item -LiteralPath $asset -Force -ErrorAction SilentlyContinue
        $limit = if ($asset.EndsWith('.attestation.jsonl')) { 2097152 } elseif (
            $asset.EndsWith('siteops-engine.json')) { 16384 } else { 536870912 }
        if (-not $item -or $item.PSIsContainer -or $item.Length -lt 1 -or $item.Length -gt $limit -or
            ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            Fail 'The source discovery asset or proof is unavailable or oversized.'
        }
        try { Require-PrivateExecutablePath $asset $directory } catch {
            Fail 'The source discovery asset or proof is unavailable or oversized.'
        }
    }
    return $directory
}
function Read-EngineReference([string]$Path, [string]$SelectedRelease, [string]$Commit, [string]$Ref, [string]$Workflow) {
    $info = Get-Item -LiteralPath $Path -Force
    if ($info.Length -lt 1 -or $info.Length -gt 16384 -or $info.PSIsContainer -or
        ($info.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        Fail 'The engine reference is unavailable or oversized.'
    }
    try {
        $raw = [Text.UTF8Encoding]::new($false, $true).GetString([IO.File]::ReadAllBytes($Path))
        $record = $raw | ConvertFrom-Json
    } catch [ArgumentException] {
        Fail 'The signed engine reference is invalid.'
    }
    $engine = $record.engine
    if ($record -isnot [pscustomobject] -or $engine -isnot [pscustomobject] -or
        -not [string]::Equals($record.apiVersion, 'siteops.release.engine/v1', [StringComparison]::Ordinal) -or
        -not [string]::Equals($record.kind, 'EngineReference', [StringComparison]::Ordinal) -or
        -not [string]::Equals($record.release, $SelectedRelease, [StringComparison]::Ordinal) -or
        -not [string]::Equals($record.revision, $Commit, [StringComparison]::Ordinal) -or
        $record.preview -isnot [bool] -or
        $record.preview -ne [string]::Equals($Workflow, 'ci.yaml', [StringComparison]::Ordinal) -or
        $engine.release -isnot [string] -or $engine.release -cnotmatch '^(siteops/)?v[0-9][0-9A-Za-z._-]{0,100}$' -or
        $engine.revision -isnot [string] -or $engine.revision -cnotmatch '^[0-9a-f]{40}$' -or
        $engine.version -isnot [string] -or $engine.version -cnotmatch '^[A-Za-z0-9][A-Za-z0-9.!+_-]{0,127}$') {
        Fail 'The signed engine reference differs from the selected content release.'
    }
    if ([string]::Equals($engine.release, $SelectedRelease, [StringComparison]::Ordinal)) {
        if (-not [string]::Equals($engine.revision, $Commit, [StringComparison]::Ordinal)) {
            Fail 'The combined engine has a different source revision.'
        }
        $engineRef = $Ref
        $engineCaller = $Workflow
    } else {
        if (-not [string]::Equals($engine.release, ('siteops/v' + $engine.version), [StringComparison]::Ordinal)) {
            Fail 'The engine reference does not select an exact engine release.'
        }
        $engineRef = 'refs/heads/main'
        $engineCaller = 'release.yaml'
    }
    foreach ($key in @('bundle', 'proof')) {
        $asset = $engine.$key
        $name = if ([string]::Equals($key, 'bundle', [StringComparison]::Ordinal)) {
            'siteops-install.zip'
        } else { 'siteops-install.zip.attestation.jsonl' }
        $limit = if ([string]::Equals($key, 'bundle', [StringComparison]::Ordinal)) { 134217728 } else { 2097152 }
        if ($asset -isnot [pscustomobject] -or
            -not [string]::Equals($asset.name, $name, [StringComparison]::Ordinal) -or
            ($asset.size -isnot [int] -and $asset.size -isnot [long]) -or
            $asset.size -lt 1 -or $asset.size -gt $limit -or
            $asset.sha256 -isnot [string] -or $asset.sha256 -cnotmatch '^[0-9a-f]{64}$') {
            Fail 'The engine reference contains invalid asset identities.'
        }
    }
    $canonical = [ordered]@{
        apiVersion = 'siteops.release.engine/v1'
        engine = [ordered]@{
            bundle = [ordered]@{ name = $engine.bundle.name; sha256 = $engine.bundle.sha256; size = $engine.bundle.size }
            proof = [ordered]@{ name = $engine.proof.name; sha256 = $engine.proof.sha256; size = $engine.proof.size }
            release = $engine.release
            revision = $engine.revision
            version = $engine.version
        }
        kind = 'EngineReference'
        preview = $record.preview
        release = $SelectedRelease
        revision = $Commit
    } | ConvertTo-Json -Compress -Depth 5
    if (-not [string]::Equals($raw, ($canonical + "`n"), [StringComparison]::Ordinal)) {
        Fail 'The engine reference has unsupported or ambiguous fields.'
    }
    return [pscustomobject]@{
        Release = $engine.release; Commit = $engine.revision; SourceRef = $engineRef
        Caller = $engineCaller; Version = $engine.version
        BundleSize = $engine.bundle.size; BundleSha = $engine.bundle.sha256
        ProofSize = $engine.proof.size; ProofSha = $engine.proof.sha256
    }
}

function Get-InstallerHelper([string]$Archive, [string]$Directory, [string]$ExpectedVersion = '') {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [IO.Compression.ZipFile]::OpenRead($Archive)
    try {
        if ($ExpectedVersion) {
            $metadata = @($zip.Entries | Where-Object {
                [string]::Equals($_.FullName, 'bundle.json', [StringComparison]::OrdinalIgnoreCase)
            })
            if ($metadata.Count -ne 1 -or $metadata[0].FullName -cne 'bundle.json' -or
                $metadata[0].Length -lt 1 -or $metadata[0].Length -gt 1048576) {
                Fail 'The bundle has no valid version metadata.'
            }
            $reader = [IO.StreamReader]::new($metadata[0].Open())
            try { $manifest = $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
            if ($manifest.package.version -isnot [string] -or $manifest.package.version -cne $ExpectedVersion) {
                Fail 'The bundle version differs from the signed content selection.'
            }
        }
        $entries = @($zip.Entries | Where-Object {
            [string]::Equals($_.FullName, 'siteops-install.py', [StringComparison]::OrdinalIgnoreCase)
        })
        if ($entries.Count -ne 1 -or $entries[0].FullName -cne 'siteops-install.py' -or
            $entries[0].Length -lt 1 -or $entries[0].Length -gt 1048576 -or
            (($entries[0].ExternalAttributes -shr 16) -band 0xF000) -notin @(0, 0x8000)) {
            Fail 'The authenticated release has no valid installer helper.'
        }
        $helper = Join-Path $Directory 'siteops-install.py'
        $incoming = $entries[0].Open()
        try {
            $output = [IO.File]::Open($helper, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
            try {
                $buffer = New-Object byte[] 65536
                $total = 0
                while (($read = $incoming.Read($buffer, 0, $buffer.Length)) -gt 0) {
                    $total += $read
                    if ($total -gt 1048576) { Fail 'The installer helper exceeds its byte limit.' }
                    $output.Write($buffer, 0, $read)
                }
                if ($total -ne $entries[0].Length) { Fail 'The installer helper is incomplete.' }
            } finally { $output.Dispose() }
        } finally { $incoming.Dispose() }
        return $helper
    } finally { $zip.Dispose() }
}
function Check-Payload([string[]]$Arguments) {
    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $output = & $python -I -S -B $installerHelper @Arguments 2>$null
        $codeExit = $LASTEXITCODE
    } finally { $ErrorActionPreference = $previousPreference }
    if ($codeExit -eq 2) { Fail 'Another Site Ops selection is installed. Use -Replace after review.' }
    if ($codeExit -eq 3) { Fail 'The exposed command belongs to another installation. Remove it with its original manager.' }
    if ($codeExit -eq 4) { Fail 'The tool has unrecognized Python startup files. Inspect it before using uv tool uninstall siteops.' }
    if ($codeExit -ne 0) { Fail 'The bundle or installed payload failed validation.' }
    $text = $output -join "`n"
    if ([Text.Encoding]::UTF8.GetByteCount($text) -gt 4096) {
        Fail 'The installer helper returned oversized results.'
    }
    $result = $text | ConvertFrom-Json
    if ($result.version -isnot [string] -or
        $result.version -cnotmatch '^[A-Za-z0-9][A-Za-z0-9.!+_-]{0,127}$' -or
        $result.wheel -isnot [string] -or $result.wheel -cnotmatch '^wheels/[^/]+\.whl$') {
        Fail 'The installer helper returned unsupported results.'
    }
    return $result
}

function Native([string]$Name) {
    $tool = Get-Command $Name -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($null -eq $tool -or $tool.Source -notlike '*.exe') { return $null }
    return $tool.Source
}
# Windows' own copy of a system tool, never one that an earlier PATH entry provides.
function Get-SystemTool([string]$Name) {
    return Join-Path ([Environment]::SystemDirectory) $Name
}
function Require-PrivateDataRoot([string]$Path, [switch]$Managed, [switch]$NoCreate) {
    function Reject([string]$Code) {
        Fail "Configure a private Site Ops data root. $Code Use trusted, non-symlinked directories."
    }
    function Read-DirectoryAcl([string]$Directory, [string]$Code) {
        try {
            $acl = Read-NodeAcl $Directory -Directory
            return [pscustomobject]@{
                Owner = $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
                Rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
            }
        } catch {
            Reject $Code
        }
    }
    if ($Path -cnotmatch '^[A-Za-z]:\\') {
        Reject 'ROOT_PATH'
    }
    try {
        $fullPath = [IO.Path]::GetFullPath($Path)
    } catch {
        Reject 'ROOT_PATH'
    }
    if ($fullPath -cne $Path) {
        Reject 'ROOT_PATH'
    }
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $trusted = @($sid, 'S-1-5-18', 'S-1-5-32-544', 'S-1-3-4')
    # The system volume can be owned by Windows Modules Installer.
    $trustedOwners = $trusted + 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
    $ancestors = [Collections.Generic.List[string]]::new()
    $parent = Split-Path -Parent $Path
    while ($parent) {
        $ancestors.Add($parent)
        $next = Split-Path -Parent $parent
        if (-not $next -or $next -eq $parent) { break }
        $parent = $next
    }
    $ancestors.Reverse()
    foreach ($ancestor in $ancestors) {
        try {
            $node = Get-Item -LiteralPath $ancestor -Force -ErrorAction Stop
        } catch {
            Reject 'ROOT_ANCESTOR_TYPE'
        }
        if (-not $node.PSIsContainer -or
            ($node.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            Reject 'ROOT_ANCESTOR_TYPE'
        }
        $access = Read-DirectoryAcl $ancestor 'ROOT_ANCESTOR_ACL'
        if ($access.Owner -notin $trustedOwners) {
            Reject 'ROOT_ANCESTOR_OWNER'
        }
        foreach ($rule in $access.Rules) {
            if ($rule.AccessControlType -ne 'Allow' -or $rule.IdentityReference.Value -in $trusted -or
                ($rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly)) {
                continue
            }
            # An ancestor must not let another user replace or relabel our private child.
            if ([int]$rule.FileSystemRights -band 0x500D0140) {
                Reject 'ROOT_ANCESTOR_ACL'
            }
        }
    }
    try {
        $exists = Test-Path -LiteralPath $Path -ErrorAction Stop
    } catch {
        Reject 'ROOT_DATA_TYPE'
    }
    if (-not $exists) {
        # A check before consent admits the ancestors and leaves the root for installation to create.
        if ($NoCreate) { return }
        try {
            New-Item -ItemType Directory -Path $Path -ErrorAction Stop | Out-Null
        } catch {
            Reject 'ROOT_DATA_CREATE'
        }
        $previousPreference = $ErrorActionPreference
        $phase = 'ROOT_DATA_OWNER'
        $owned = $false
        $protected = $false
        $icacls = Get-SystemTool 'icacls.exe'
        try {
            $ErrorActionPreference = 'Continue'
            & $icacls $Path /setowner "*$sid" *> $null
            $owned = $LASTEXITCODE -eq 0
            if ($owned) {
                $phase = 'ROOT_DATA_ACL'
                & $icacls $Path /inheritance:r /grant:r "*${sid}:(OI)(CI)F" *> $null
                $protected = $LASTEXITCODE -eq 0
            }
        } catch {
            Reject $phase
        } finally {
            $ErrorActionPreference = $previousPreference
        }
        if (-not $owned) {
            Reject 'ROOT_DATA_OWNER'
        }
        if (-not $protected) {
            Reject 'ROOT_DATA_ACL'
        }
    }
    try {
        $node = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
    } catch {
        Reject 'ROOT_DATA_TYPE'
    }
    if (-not $node.PSIsContainer -or ($node.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        Reject 'ROOT_DATA_TYPE'
    }
    $access = Read-DirectoryAcl $Path 'ROOT_DATA_ACL'
    if (($Managed -and $access.Owner -notin $trustedOwners) -or
        (-not $Managed -and $access.Owner -cne $sid)) {
        Reject 'ROOT_DATA_OWNER'
    }
    foreach ($rule in $access.Rules) {
        if ($rule.AccessControlType -eq 'Allow' -and $rule.IdentityReference.Value -notin $trusted -and
            (-not $Managed -or ([int]$rule.FileSystemRights -band 0x500D0156))) {
            Reject 'ROOT_DATA_ACL'
        }
    }
}
function Ensure-UvStorage([string]$Path) {
    if ($Path -cnotmatch '^[A-Za-z]:\\' -or [IO.Path]::GetFullPath($Path) -cne $Path) {
        Fail 'Select an absolute canonical uv storage directory.'
    }
    $missing = [Collections.Generic.List[string]]::new()
    $current = $Path
    while (-not (Test-Path -LiteralPath $current)) {
        $missing.Add($current)
        $parent = Split-Path -Parent $current
        if (-not $parent -or $parent -eq $current) { Fail 'The uv storage ancestry is unavailable.' }
        $current = $parent
    }
    $missing.Reverse()
    foreach ($directory in $missing) { Require-PrivateDataRoot $directory -Managed }
    Require-PrivateDataRoot $Path -Managed
}
# uv's report can name the runtime source, so it only selects one of these messages.
function Get-RuntimeFailure([string[]]$Report, [string]$Version) {
    $remedy = "Allow uv's runtime source, set an approved HTTPS UV_PYTHON_INSTALL_MIRROR, or prepare the runtime with uv python install $Version --no-bin --no-registry, then retry."
    $mismatch = "Hash mismatch for ``cpython-$Version-windows-x86_64-none``"
    foreach ($line in $Report) {
        if ($line -and $line.Contains($mismatch)) {
            return "The downloaded CPython $Version archive did not match its expected digest and was not used. Check the runtime source, mirror or proxy that served it, including UV_PYTHON_INSTALL_MIRROR if it is set."
        }
    }
    foreach ($line in $Report) {
        if ($line -and $line.Contains('Failed to download ')) {
            return "CPython $Version could not be downloaded. Its runtime source, mirror or proxy could not be reached or refused the request. $remedy"
        }
    }
    return "CPython $Version could not be provisioned through uv. $remedy"
}
# Runs a tool that this script starts without the caller's Python settings, which would change the
# code a Python program runs, as the Bash bootstrap's env -u does. -ClearUv also removes uv settings
# outside -KeepUv. -Set gives the tool its own settings, and -Utf8 reads its output as UTF-8, which
# Windows PowerShell would otherwise decode with the console code page. Nothing changes before the
# try, so a failure or a stopped pipeline always gives the caller's session every setting back. An
# unset setting is removed with [NullString]::Value, since PowerShell 7 passes $null to a .NET
# string as an empty one, which would leave the variable present.
function Invoke-Tool([scriptblock]$Run, [switch]$ClearUv, [string[]]$KeepUv, [hashtable]$Set = @{}, [switch]$Utf8) {
    $private:saved = @{}
    $private:encoding = $null
    $private:item = $null
    $private:name = $null
    try {
        foreach ($item in @(Get-ChildItem Env:)) {
            if ($item.Name -like 'PYTHON*' -or $item.Name -in @('VIRTUAL_ENV', 'CONDA_PREFIX') -or
                ($ClearUv -and $item.Name -like 'UV_*' -and $item.Name -notin $KeepUv)) {
                $saved[$item.Name] = $item.Value
            }
        }
        foreach ($name in $Set.Keys) { $saved[$name] = [Environment]::GetEnvironmentVariable($name) }
        foreach ($name in @($saved.Keys)) {
            if ($null -eq $Set[$name]) { [Environment]::SetEnvironmentVariable($name, [NullString]::Value) }
            else { [Environment]::SetEnvironmentVariable($name, $Set[$name]) }
        }
        if ($Utf8) {
            try {
                $encoding = [Console]::OutputEncoding
                [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
            } catch [IO.IOException] {
                # Without a console, PowerShell keeps its own decoding.
            }
        }
        & $Run
    } finally {
        foreach ($name in $saved.Keys) {
            if ($null -eq $saved[$name]) { [Environment]::SetEnvironmentVariable($name, [NullString]::Value) }
            else { [Environment]::SetEnvironmentVariable($name, $saved[$name]) }
        }
        if ($encoding) {
            try { [Console]::OutputEncoding = $encoding } catch [IO.IOException] { }
        }
    }
}
# -Runtime names the CPython version that a python install provisions, so its failure names a cause.
function Invoke-Uv([string]$Executable, [string[]]$Arguments, [string]$Runtime) {
    if ($env:UV_INSECURE_HOST -or $env:UV_PYTHON_DOWNLOADS_JSON_URL -or
        ($env:UV_INSECURE_NO_ZIP_VALIDATION -and
         $env:UV_INSECURE_NO_ZIP_VALIDATION -notin @('0', 'false'))) {
        Fail 'Remove insecure uv settings and custom runtime catalogs before verified installation.'
    }
    if ($env:UV_PYTHON_INSTALL_MIRROR) {
        $mirror = $null
        if (-not [uri]::TryCreate($env:UV_PYTHON_INSTALL_MIRROR, [UriKind]::Absolute, [ref]$mirror) -or
            $mirror.Scheme -cne 'https' -or -not $mirror.Host) {
            Fail 'Select an approved HTTPS Python runtime mirror.'
        }
    }
    $settings = @{}
    if ($script:UvCacheDir) { $settings['UV_CACHE_DIR'] = $script:UvCacheDir }
    $lines = [Collections.Generic.List[string]]::new()
    $report = [Collections.Generic.List[string]]::new()
    $bytes = 0
    $reported = 0
    # uv writes UTF-8, and this script uses the directories it reports.
    Invoke-Tool -ClearUv -KeepUv @(
        'UV_TOOL_DIR', 'UV_TOOL_BIN_DIR', 'UV_PYTHON_INSTALL_DIR', 'UV_PYTHON_INSTALL_MIRROR'
    ) -Set $settings -Utf8 {
        $ErrorActionPreference = 'Continue'
        $global:LASTEXITCODE = 1
        & $Executable @Arguments --no-config --system-certs --no-progress 2>&1
    } | ForEach-Object {
        if ($_ -is [Management.Automation.ErrorRecord]) {
            $text = [string]$_
            $reported += [Text.Encoding]::UTF8.GetByteCount($text) + 1
            if ($Runtime -and $reported -le 65536) { $report.Add($text) }
            return
        }
        $bytes += [Text.Encoding]::UTF8.GetByteCount($_) + 1
        if ($bytes -gt 1048576) { Fail 'The uv observation exceeds its byte limit.' }
        $lines.Add($_)
    }
    $code = $LASTEXITCODE
    if ($code -ne 0) {
        if ($Runtime) { Fail (Get-RuntimeFailure $report $Runtime) }
        Fail 'The selected uv operation failed. Inspect the approved tool and runtime source.'
    }
    return ($lines -join "`n")
}
function Require-PrivateExecutablePath([string]$Path, [string]$PrivateRoot, [switch]$Optional) {
    function Reject([string]$Code) {
        $message = "Choose a private Windows tool location. $Code Use trusted directories and the selected executable."
        if ($Optional) { throw [Security.SecurityException]::new($message) }
        Fail $message
    }
    if ($Path -cnotmatch '^[A-Za-z]:\\' -or $PrivateRoot -cnotmatch '^[A-Za-z]:\\') {
        Reject 'TOOL_PATH'
    }
    try {
        $fullPath = [IO.Path]::GetFullPath($Path)
        $fullRoot = [IO.Path]::GetFullPath($PrivateRoot)
    } catch {
        Reject 'TOOL_PATH'
    }
    if ($fullPath -cne $Path -or $fullRoot -cne $PrivateRoot) {
        Reject 'TOOL_PATH'
    }
    $root = $PrivateRoot.TrimEnd('\')
    # A root equal to the file applies the ancestor rules to every directory, as for an installed tool.
    if (-not [string]::Equals($Path, $root, [StringComparison]::OrdinalIgnoreCase) -and
        -not $Path.StartsWith($root + '\', [StringComparison]::OrdinalIgnoreCase)) {
        Reject 'TOOL_PATH'
    }
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    # Windows Modules Installer owns and writes the protected program directories.
    $trusted = @($sid, 'S-1-5-18', 'S-1-5-32-544', 'S-1-3-4',
                 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464')
    $nodes = [Collections.Generic.List[string]]::new()
    $parent = Split-Path -Parent $Path
    while ($parent) {
        $nodes.Add($parent)
        $next = Split-Path -Parent $parent
        if (-not $next -or $next -eq $parent) { break }
        $parent = $next
    }
    $nodes.Reverse()
    $nodes.Add($Path)
    foreach ($nodePath in $nodes) {
        $isFile = $nodePath -ceq $Path
        try {
            $node = Get-Item -LiteralPath $nodePath -Force -ErrorAction Stop
        } catch {
            Reject 'TOOL_TYPE'
        }
        if (($isFile -and $node.PSIsContainer) -or
            (-not $isFile -and -not $node.PSIsContainer)) {
            Reject 'TOOL_TYPE'
        }
        if ($node.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            Reject 'TOOL_TYPE'
        }
        try {
            $acl = Read-NodeAcl $nodePath -Directory:(-not $isFile)
            $owner = $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
            $rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
        } catch {
            Reject 'TOOL_ACL'
        }
        if ($owner -notin $trusted) {
            Reject 'TOOL_OWNER'
        }
        $privateNode = $isFile -or
            [string]::Equals($nodePath, $root, [StringComparison]::OrdinalIgnoreCase) -or
            $nodePath.StartsWith($root + '\', [StringComparison]::OrdinalIgnoreCase)
        # Within the selected tool root, create-only rights can plant files loaded by an executable.
        $unsafeRights = if ($privateNode) { 0x500D0156 } else { 0x500D0140 }
        foreach ($rule in $rules) {
            if ($rule.AccessControlType -ne 'Allow' -or $rule.IdentityReference.Value -in $trusted -or
                ($rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly)) {
                continue
            }
            if ([int]$rule.FileSystemRights -band $unsafeRights) {
                Reject 'TOOL_ACL'
            }
        }
    }
}
function Require-PrivateRuntimeTree([string]$Root, [string]$Storage, [string]$Interpreter) {
    $null = Require-PrivateExecutablePath $Interpreter $Storage
    Require-PrivateDataRoot $Root -Managed
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $trusted = @($sid, 'S-1-5-18', 'S-1-5-32-544', 'S-1-3-4')
    $trustedOwners = $trusted + 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
    $pending = [Collections.Generic.Queue[object]]::new()
    $pending.Enqueue([pscustomobject]@{ Path = $Root; Depth = 0 })
    $count = 0
    while ($pending.Count) {
        $directory = $pending.Dequeue()
        try {
            foreach ($path in [IO.Directory]::EnumerateFileSystemEntries($directory.Path)) {
                $count++
                if ($count -gt 16384 -or $directory.Depth -ge 32) {
                    Fail 'The selected Python runtime exceeds its safe traversal limits.'
                }
                try {
                    $attributes = [IO.File]::GetAttributes($path)
                    if ($attributes -band [IO.FileAttributes]::ReparsePoint) {
                        Fail 'RUNTIME_TYPE: A selected Python runtime contains a redirected entry.'
                    }
                    $isDirectory = ($attributes -band [IO.FileAttributes]::Directory) -ne 0
                    $acl = Read-NodeAcl $path -Directory:$isDirectory
                    $owner = $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
                    $rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
                } catch [UnauthorizedAccessException] {
                    Fail 'RUNTIME_ACL: A selected Python runtime cannot be inspected.'
                } catch [IO.IOException] {
                    Fail 'RUNTIME_TYPE: A selected Python runtime cannot be inspected.'
                }
                if ($owner -notin $trustedOwners) {
                    Fail 'RUNTIME_OWNER: A selected Python runtime has an untrusted owner.'
                }
                foreach ($rule in $rules) {
                    if ($rule.AccessControlType -ne 'Allow' -or $rule.IdentityReference.Value -in $trusted -or
                        ($rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly)) {
                        continue
                    }
                    if ([int]$rule.FileSystemRights -band 0x500D0156) {
                        Fail 'RUNTIME_ACL: A selected Python runtime is writable by another user.'
                    }
                }
                if ($isDirectory) {
                    $pending.Enqueue([pscustomobject]@{ Path = $path; Depth = $directory.Depth + 1 })
                }
            }
        } catch [UnauthorizedAccessException] {
            Fail 'RUNTIME_ACL: A selected Python runtime cannot be enumerated.'
        } catch [IO.IOException] {
            Fail 'RUNTIME_TYPE: A selected Python runtime cannot be enumerated.'
        }
    }
}
function Assert-UvArchive([string]$Archive, [string]$Executable = '') {
    if ((Get-Item -LiteralPath $Archive -Force).Length -ne 18039150 -or
        (Get-FileHash -LiteralPath $Archive -Algorithm SHA256).Hash.ToLowerInvariant() -cne
            '95f9bc30fbb3574d276e28ac4a6de932d25153645853d13da8c21eec3bc88d06') {
        Fail 'The native uv archive differs from the selected release.'
    }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [IO.Compression.ZipFile]::OpenRead($Archive)
    try {
        $expected = @{ 'uv.exe' = 42547504; 'uvx.exe' = 348976; 'uvw.exe' = 348976 }
        $members = @($zip.Entries)
        if ($members.Count -ne 3 -or
            @($members | Where-Object {
                -not $expected.ContainsKey($_.FullName) -or
                $_.Length -ne $expected[$_.FullName] -or
                (($($_.ExternalAttributes) -shr 16) -band 0xF000) -notin @(0, 0x8000)
            }).Count -ne 0 -or
            @($members | Select-Object -ExpandProperty FullName -Unique).Count -ne 3) {
            Fail 'The native uv archive has an unexpected inventory.'
        }
        if ($Executable) {
            $inputStream = ($members | Where-Object { $_.FullName -ceq 'uv.exe' })[0].Open()
            try {
                $output = [IO.File]::Open($Executable, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
                try {
                    $buffer = New-Object byte[] 65536
                    $size = 0
                    while (($read = $inputStream.Read($buffer, 0, $buffer.Length)) -gt 0) {
                        $size += $read
                        if ($size -gt 42547504) { Fail 'The native uv executable exceeds its byte limit.' }
                        $output.Write($buffer, 0, $read)
                    }
                    if ($size -ne 42547504) { Fail 'The native uv executable is incomplete.' }
                } finally { $output.Dispose() }
            } finally { $inputStream.Dispose() }
        }
    } finally { $zip.Dispose() }
}
function Assert-PinnedUv([string]$Executable, [string]$Root) {
    Require-PrivateExecutablePath $Executable $Root
    if ((Get-Item -LiteralPath $Executable -Force).Length -ne 42547504 -or
        (Get-FileHash -LiteralPath $Executable -Algorithm SHA256).Hash.ToLowerInvariant() -cne
            'a0d2742d49564a32488753b02e76276e7b5ef1b1ea8cf30bcbf06ee28f60cd73') {
        Fail 'The retained native uv executable differs from the selected release.'
    }
}
function Select-Uv([string]$Data, [string]$Downloads, [string]$Curl) {
    $available = Native 'uv.exe'
    if ($available) {
        $admitted = $false
        try {
            Require-PrivateExecutablePath $available (Split-Path -Parent $available) -Optional
            $admitted = $true
        } catch [Security.SecurityException] {
            Stage 'Keep: the other uv installation unchanged. Use a pinned Site Ops tooling copy.'
        }
        if ($admitted) {
            if ((Get-Item -LiteralPath $available -Force).Length -eq 42547504 -and
                (Get-FileHash -LiteralPath $available -Algorithm SHA256).Hash.ToLowerInvariant() -ceq
                    'a0d2742d49564a32488753b02e76276e7b5ef1b1ea8cf30bcbf06ee28f60cd73') {
                Stage 'Keep: the selected qualified uv installation.'
                return $available
            }
            Stage 'Keep: the other uv installation unchanged. Use a pinned Site Ops tooling copy.'
        }
    }
    if (-not $available) {
        $commandHome = if ($env:UV_TOOL_BIN_DIR) {
            $env:UV_TOOL_BIN_DIR
        } else {
            Join-Path $env:USERPROFILE '.local\bin'
        }
        Ensure-UvStorage $commandHome
        $maintenance = Join-Path $commandHome 'uv.exe'
        if (Test-Path -LiteralPath $maintenance) {
            Assert-PinnedUv $maintenance $commandHome
            Stage 'Keep: the selected qualified uv maintenance command.'
            return $maintenance
        }
    }
    $parent = Join-Path $Data 'tools\uv'
    Ensure-UvStorage $parent
    $cache = Join-Path $parent '0.12.20'
    $archive = Join-Path $cache 'uv-windows.zip'
    $uv = Join-Path $cache 'uv.exe'
    if (Test-Path -LiteralPath $cache) {
        Require-PrivateDataRoot $cache
        if (@(Get-ChildItem -LiteralPath $cache -Force).Count -ne 2) {
            Fail 'The native uv tooling cache has an unexpected inventory. Inspect it before repair.'
        }
        Require-PrivateExecutablePath $archive $cache
        Assert-UvArchive $archive
        Assert-PinnedUv $uv $cache
    } else {
        $incoming = Join-Path $Downloads 'uv-windows.zip'
        & $Curl -q --fail --silent --show-error --location --proto '=https' --proto-redir '=https' `
            --tlsv1.2 --max-redirs 3 --max-time 180 --max-filesize 18039150 `
            --output $incoming 'https://github.com/astral-sh/uv/releases/download/0.12.20/uv-x86_64-pc-windows-msvc.zip'
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $incoming -PathType Leaf)) {
            Fail 'The native uv archive could not be downloaded.'
        }
        Assert-UvArchive $incoming (Join-Path $Downloads 'uv.exe')
        Assert-PinnedUv (Join-Path $Downloads 'uv.exe') $Downloads
        Require-PrivateDataRoot $cache
        Move-Item -LiteralPath $incoming -Destination $archive -ErrorAction Stop
        Move-Item -LiteralPath (Join-Path $Downloads 'uv.exe') -Destination $uv -ErrorAction Stop
        Require-PrivateExecutablePath $archive $cache
        Assert-UvArchive $archive
        Assert-PinnedUv $uv $cache
    }
    if (-not $available) {
        try {
            [IO.File]::Copy($uv, $maintenance, $false)
        } catch [IO.IOException] {
            Fail 'An unrelated uv command occupies the native maintenance location. Inspect it before installation.'
        }
        Assert-PinnedUv $maintenance $commandHome
        Stage "uv maintenance directory: $commandHome. Add it to your PATH if needed."
    }
    return $uv
}
function Get-ManagedPythonCandidates([string]$Directory) {
    Require-PrivateDataRoot $Directory -Managed
    $count = 0
    try {
        foreach ($path in [IO.Directory]::EnumerateFileSystemEntries($Directory)) {
            $count++
            if ($count -gt 1024) {
                Fail 'The uv-managed Python directory exceeds its safe inventory limit.'
            }
            $name = [IO.Path]::GetFileName($path)
            if ($name -cnotmatch '^cpython-(3\.(?:10|11|12|13|14)\.[0-9]+)-windows-x86_64-none$') {
                continue
            }
            $version = $Matches[1]
            $python = Join-Path $path 'python.exe'
            [pscustomobject]@{ Version = $version; Python = $python }
        }
    } catch [UnauthorizedAccessException] {
        Fail 'The uv-managed Python inventory cannot be inspected.'
    } catch [IO.IOException] {
        Fail 'The uv-managed Python inventory cannot be inspected.'
    }
}
# Returns 'cpython MAJOR MINOR PATCH True PATH' for a 64-bit CPython, or $null when it does not run.
# JSON carries a non-ASCII path in ASCII, whatever code page encodes and decodes the output.
function Read-PythonIdentity([string]$Python) {
    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $identity = & $Python -I -S -B -c 'import json,sys;print(json.dumps([sys.implementation.name,*sys.version_info[:3],sys.maxsize>4294967296,sys._base_executable]))' 2>$null
        $code = $LASTEXITCODE
    } finally { $ErrorActionPreference = $previousPreference }
    if ($code -ne 0) { return $null }
    try { $values = @($identity | ConvertFrom-Json) } catch { return $null }
    # Windows PowerShell returns a JSON array as one object.
    if ($values.Count -eq 1 -and $values[0] -is [array]) { $values = $values[0] }
    if ($values.Count -ne 6) { return $null }
    return ($values | ForEach-Object { [string]$_ }) -join ' '
}
function Select-ManagedPython([string]$Uv, [string]$Directory, [string]$Tools) {
    # An existing Site Ops tool keeps its bound runtime. A new installation uses the pinned
    # runtime, and uv provisions it when it is absent.
    $pinned = '3.14.7'
    $siteopsHome = Join-Path $Tools 'siteops'
    $existingVersion = ''
    $existingHome = ''
    if (Test-Path -LiteralPath $siteopsHome) {
        Require-PrivateDataRoot $siteopsHome -Managed
        $configuration = Join-Path $siteopsHome 'pyvenv.cfg'
        Require-PrivateExecutablePath $configuration $Tools
        if ((Get-Item -LiteralPath $configuration).Length -gt 65536) {
            Fail 'The current Site Ops runtime configuration exceeds its byte limit.'
        }
        $text = [IO.File]::ReadAllText($configuration)
        $versionMatch = [regex]::Match($text, '(?m)^version_info\s*=\s*(3\.(?:10|11|12|13|14)\.[0-9]+)\s*$')
        $homeMatch = [regex]::Match($text, '(?m)^home\s*=\s*(.+?)\s*$')
        if (-not $versionMatch.Success -or -not $homeMatch.Success) {
            Fail 'The current Site Ops runtime configuration needs inspection.'
        }
        $existingVersion = $versionMatch.Groups[1].Value
        $existingHome = $homeMatch.Groups[1].Value
    }
    $records = @(Get-ManagedPythonCandidates $Directory)
    $selected = $null
    if ($existingVersion) {
        $selected = @($records | Where-Object {
            $_.Version -ceq $existingVersion -and
            [string]::Equals((Split-Path -Parent $_.Python), $existingHome, [StringComparison]::OrdinalIgnoreCase)
        } | Select-Object -First 1)
        if ($selected.Count -ne 1) {
            Fail 'The existing Site Ops runtime is not an available uv-managed Python. Inspect it or run uv tool uninstall siteops after review, then retry.'
        } else { $selected = $selected[0] }
    }
    if (-not $selected) {
        $selected = $records | Where-Object { $_.Version -ceq $pinned } | Select-Object -First 1
    }
    if (-not $selected) {
        $concrete = Join-Path $Directory "cpython-$pinned-windows-x86_64-none"
        if (Test-Path -LiteralPath $concrete) {
            Fail 'The uv-managed Python installation is incomplete. Inspect it before repair.'
        }
        Stage "Provisioning uv-managed CPython $pinned without command aliases or registry changes."
        $null = Invoke-Uv $Uv @('python', 'install', $pinned, '--no-bin', '--no-registry') -Runtime $pinned
        $matches = @(Get-ManagedPythonCandidates $Directory | Where-Object {
            $_.Version -ceq $pinned -and
            [string]::Equals($_.Python, (Join-Path $concrete 'python.exe'), [StringComparison]::OrdinalIgnoreCase)
        })
        if ($matches.Count -ne 1) { Fail 'The selected uv-managed Python is unavailable.' }
        $selected = $matches[0]
    }
    $python = $selected.Python
    Require-PrivateDataRoot (Split-Path -Parent $python) -Managed
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        Fail 'The uv-managed Python installation is incomplete. Inspect it before repair.'
    }
    Require-PrivateRuntimeTree (Split-Path -Parent $python) $Directory $python
    $parts = $selected.Version.Split('.')
    if ((Read-PythonIdentity $python) -cne "cpython $($parts[0]) $($parts[1]) $($parts[2]) True $python") {
        Fail 'The selected concrete uv-managed Python differs from the installed runtime.'
    }
    return $python
}
function Select-GitHubCli() {
    $path = Native 'gh.exe'
    $version = ''
    if ($path) {
        try {
            # The verifier runs only after its file and every parent pass admission.
            Require-PrivateExecutablePath $path $path -Optional
        } catch [Security.SecurityException] {
            Fail 'The GitHub CLI executable must be owned by an administrator or the current user and protected from other users.'
        }
        $version = Invoke-Tool -Set @{ GH_TELEMETRY = 'false' } { & $path version 2>$null } | Select-Object -First 1
    }
    if ($version -cnotmatch '^gh version 2\.([0-9]+)\.[0-9]+' -or [int]$Matches[1] -lt 95) {
        Fail 'GitHub CLI 2.95 or newer is required. Install it from https://cli.github.com, then retry.'
    }
    return $path
}
function Select-Curl() {
    $curl = Get-SystemTool 'curl.exe'
    if (-not (Test-Path -LiteralPath $curl -PathType Leaf)) {
        Fail 'Windows curl.exe is required for anonymous HTTPS downloads.'
    }
    return $curl
}
function Test-ElevatedToken() {
    $principal = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}
# Returns the saved PATH text, '' when none is saved, or $null when the value is not a string.
function Read-SavedPath([string]$Scope) {
    $key = if ($Scope -ceq 'Machine') {
        [Microsoft.Win32.Registry]::LocalMachine.OpenSubKey('SYSTEM\CurrentControlSet\Control\Session Manager\Environment')
    } else {
        [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey('Environment')
    }
    if (-not $key) { return '' }
    try { $value = $key.GetValue('Path', '') } finally { $key.Dispose() }
    if ($value -isnot [string]) { return $null }
    return $value
}
# Returns a saved PATH as its registry kind and unexpanded text, or $null when it is not text.
function Read-RawPath($Key) {
    $absent = @{ Kind = 'None'; Value = '' }
    if (-not $Key) { return $absent }
    try {
        if (@($Key.GetValueNames()) -notcontains 'Path') { return $absent }
        $kind = $Key.GetValueKind('Path').ToString()
        $value = $Key.GetValue('Path', '', [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
    } finally { $Key.Dispose() }
    if (($kind -cne 'String' -and $kind -cne 'ExpandString') -or $value -isnot [string]) { return $null }
    return @{ Kind = $kind; Value = $value }
}
function Read-RawUserPath() {
    return Read-RawPath ([Microsoft.Win32.Registry]::CurrentUser.OpenSubKey('Environment'))
}
# A saved entry names the same directory everywhere only with a drive and root, or as a UNC share.
function Test-QualifiedPath([string]$Path) {
    return $Path -match '^[A-Za-z]:[\\/]' -or $Path -match '^[\\/]{2}[^\\/?.][^\\/]*[\\/][^\\/]+'
}
# Returns the folder that every PowerShell release searches for a PATH entry, or '' when any release skips it.
# Command discovery ignores white space before an entry and searches no quoted entry. Windows PowerShell and
# PowerShell 7.6 or earlier search no entry with white space after it. PowerShell 7.7 and later ignore that white
# space too, and -TrimEnd returns the folder they search.
function Get-SearchedFolder([string]$Entry, [switch]$TrimEnd) {
    $folder = $Entry.TrimStart()
    if ($TrimEnd) { $folder = $folder.TrimEnd() }
    if (-not $folder -or $folder.Contains('"') -or $folder.TrimEnd() -cne $folder) { return '' }
    return $folder
}
# Returns the volume and file ID of a file, or '' when it cannot be opened or the helper cannot be compiled or used.
# Spellings that Windows resolves to one file, such as other letter case, a trailing dot, a .. segment or a link,
# share its identity.
function Get-FileIdentity([string]$Path) {
    if (-not ('SiteOpsFileIdentity' -as [type])) {
        # A host that blocks compiling the helper leaves every identity unknown.
        if ($script:FileIdentityBlocked) { return '' }
        try {
            Add-Type -TypeDefinition @'
            using System;
            using System.Runtime.InteropServices;
            using Microsoft.Win32.SafeHandles;
            public static class SiteOpsFileIdentity {
                [StructLayout(LayoutKind.Sequential)]
                private struct FileIdInfo { public ulong Volume; public ulong Low; public ulong High; }
                [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
                private static extern SafeFileHandle CreateFileW(string name, uint access, uint share,
                    IntPtr security, uint disposition, uint flags, IntPtr template);
                [DllImport("kernel32.dll", SetLastError = true)]
                private static extern bool GetFileInformationByHandleEx(SafeFileHandle file, int kind,
                    out FileIdInfo info, int size);
                public static string Of(string path) {
                    // Opens an existing file, not a directory, for its attributes only, with every sharing mode.
                    using (SafeFileHandle file = CreateFileW(path, 0x80, 7, IntPtr.Zero, 3, 0, IntPtr.Zero)) {
                        FileIdInfo info;
                        // 18 is FileIdInfo.
                        if (file.IsInvalid || !GetFileInformationByHandleEx(file, 18, out info,
                            Marshal.SizeOf(typeof(FileIdInfo)))) {
                            return "";
                        }
                        return info.Volume.ToString("x16") + ":" + info.High.ToString("x16") + info.Low.ToString("x16");
                    }
                }
            }
'@
        } catch {
            $script:FileIdentityBlocked = $true
            return ''
        }
    }
    try { return [SiteOpsFileIdentity]::Of($Path) } catch { return '' }
}
# An entry holds this installation when the siteops.exe that every PowerShell release finds through it is the
# installed file, or when it is exactly the command directory text, which needs no file IDs. With -Qualified, an
# entry relative to the current drive, such as \Users\x or C:Users\x, never matches.
function Test-SameDirectory([string]$Entry, [string]$Directory, [switch]$Qualified) {
    $folder = Get-SearchedFolder $Entry
    if (-not $folder) { return $false }
    if (-not (Test-QualifiedPath $folder) -and ($Qualified -or $folder -notmatch '^[\\/](?![\\/])')) {
        return $false
    }
    if ([string]::Equals($folder, $Directory, [StringComparison]::Ordinal)) { return $true }
    $installed = Get-FileIdentity ($Directory + '\siteops.exe')
    return [bool]$installed -and (Get-FileIdentity ($folder + '\siteops.exe')) -ceq $installed
}
function Save-CommandDirectory([string]$Uv, [string]$Directory) {
    $saved = Read-SavedPath 'User'
    if ($null -eq $saved) { return 'failed' }
    foreach ($entry in $saved.Split(';')) {
        if (Test-SameDirectory $entry $Directory -Qualified) { return 'present' }
    }
    # uv saves the whole value as REG_EXPAND_SZ, so any %NAME% saved as plain text would start to expand.
    if ($Directory.Contains('%')) { return 'directory' }
    $before = Read-RawUserPath
    if ($null -eq $before) { return 'failed' }
    if ($before.Kind -ceq 'String' -and $before.Value.Contains('%')) { return 'literal' }
    # uv prepends the directory that uv tool dir --bin reports, keeping other entries and their order.
    try { $null = Invoke-Uv $Uv @('tool', 'update-shell') } catch { return 'failed' }
    $after = Read-RawUserPath
    if ($null -eq $after) { return 'failed' }
    # uv reports success without saving when the directory text appears inside any entry, such as a longer path.
    if ($after.Kind -ceq $before.Kind -and $after.Value -ceq $before.Value) { return 'unchanged' }
    if ($after.Kind -cne 'ExpandString') { return 'failed' }
    $added = $after.Value
    if ($before.Value) {
        if (-not $added.EndsWith(';' + $before.Value, [StringComparison]::Ordinal)) { return 'failed' }
        $added = $added.Substring(0, $added.Length - $before.Value.Length - 1)
    }
    if ($added.Contains(';') -or -not (Test-SameDirectory $added $Directory -Qualified)) { return 'failed' }
    return 'added'
}
# A new terminal searches the machine PATH entries before the user entries.
function Find-EarlierSiteOps([string]$Directory) {
    $extensions = @($env:PATHEXT -split ';' | Where-Object { $_ -cmatch '^\.[A-Za-z0-9]+$' })
    if (-not $extensions) { $extensions = @('.COM', '.EXE', '.BAT', '.CMD') }
    # In each folder, PowerShell runs a siteops.ps1 script before any file named by PATHEXT.
    $extensions = @('.PS1') + @($extensions | Where-Object { $_.ToUpperInvariant() -cne '.PS1' })
    $installed = Get-FileIdentity ($Directory + '\siteops.exe')
    # PowerShell 7.7 and later also search an entry with white space after it, so their terminals can find another
    # command first.
    foreach ($trimEnd in @($false, $true)) {
        :search foreach ($scope in @('Machine', 'User')) {
            $saved = Read-SavedPath $scope
            if (-not $saved) { continue }
            foreach ($entry in $saved.Split(';')) {
                # Only an entry that command discovery searches can run another command first.
                $folder = Get-SearchedFolder $entry -TrimEnd:$trimEnd
                if (-not $folder -or -not [IO.Path]::IsPathRooted($folder)) { continue }
                foreach ($extension in $extensions) {
                    try {
                        $candidate = Join-Path $folder ('siteops' + $extension.ToLowerInvariant())
                        if (-not [IO.File]::Exists($candidate)) { continue }
                    } catch { continue }
                    # The first command found decides. Another spelling of the command directory, or a link to it,
                    # runs this installation, and a file without a known identity cannot be told apart from it.
                    $found = Get-FileIdentity $candidate
                    if ($installed -and $found -and $found -cne $installed) { return $candidate }
                    break search
                }
            }
        }
    }
    return $null
}
function Write-PathSteps([string]$Uv, [string]$Directory, [switch]$WithoutUv) {
    # PowerShell also ends a single quoted string at the typographic quotes U+2018 to U+201B.
    $folder = [Management.Automation.Language.CodeGeneration]::EscapeSingleQuotedStringContent($Directory)
    $tool = [Management.Automation.Language.CodeGeneration]::EscapeSingleQuotedStringContent($Uv)
    Stage "To use siteops in this terminal, run: `$env:Path = '$folder;' + `$env:Path"
    if ($WithoutUv) {
        Stage 'For new terminals, add the directory to your user PATH yourself, for example in Edit environment variables for your account.'
    } else {
        Stage "For new terminals, add the directory to your user PATH, for example with: & '$tool' tool update-shell"
    }
}

if ($ContentRelease) {
    if ($Release -or $ContentRelease -cnotmatch '^v[0-9][0-9A-Za-z._-]{0,100}$') {
        Fail 'Choose either -Release for an engine or -ContentRelease for its signed engine selection.'
    }
    $Release = $ContentRelease
}
if ($Release -cnotmatch '^(siteops/)?v[0-9][0-9A-Za-z._-]{0,100}$' -or
    ($PSBoundParameters.ContainsKey('SourceCommit') -and $SourceCommit -cnotmatch '^[0-9a-f]{40}$') -or
    $Repository -cnotmatch '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$' -or
    $SourceRef -cnotmatch '^refs/heads/[A-Za-z0-9._/-]+$' -or
    $SourceRef.Contains('..')) {
    Fail 'Select an exact release, full source commit, and approved publisher.'
}
if ($EnrollSource -and $EnrollSource -cnotmatch '^[a-z][a-z0-9-]{0,39}$') {
    Fail 'Choose a lowercase approved source name.'
}
if ($EnrollSource -and ($Caller -cne 'release.yaml' -or $SourceRef -cne 'refs/heads/main')) {
    Fail 'Source enrollment applies to releases built by release.yaml from refs/heads/main. Enroll other builds with explicit trust files.'
}
if (-not [Environment]::Is64BitOperatingSystem -or
    [Environment]::OSVersion.Version.Major -lt 10) {
    Fail 'A supported Windows x64 machine is required.'
}
$curl = Select-Curl
$gh = Select-GitHubCli
$commitSupplied = $PSBoundParameters.ContainsKey('SourceCommit')
$discoveryAssets = $null
$discoverySubject = if ($ContentRelease) { 'siteops-engine.json' } else { 'siteops-install.zip' }
$discoveryWorkflow = if ($ContentRelease) { '_release-candidate.yaml' } else { '_siteops-distribution.yaml' }
if (-not $commitSupplied -and $DryRun) {
    $discoveryAssets = Select-LocalDiscoveryEvidence $discoverySubject
    if (-not $discoveryAssets) {
        Fail 'Source discovery in preview requires the release asset and proof beside the bootstrap script.'
    }
    $subject = Join-Path $discoveryAssets $discoverySubject
    $SourceCommit = Find-SourceCommit $subject $discoveryWorkflow
    Verify-ReleaseAsset $subject $SourceCommit $SourceRef $Caller $discoveryWorkflow
    Stage "Discovered source commit: $SourceCommit."
}
if ($SourceCommit) {
    Stage "Release: $Release ($SourceCommit) from $Repository."
} else {
    Stage "Release: $Release from $Repository. The source commit will be discovered."
}
Stage 'Uses the installed GitHub CLI, checksum-pinned uv 0.12.20, and uv-managed Python.'
Stage 'A new installation uses CPython 3.14.7. An existing Site Ops installation keeps its runtime.'
Stage 'Existing uv and Python installations are not upgraded. No account is signed in.'
if (Test-ElevatedToken) {
    Stage 'This terminal is elevated. Site Ops installs for the current user and needs no administrator rights.'
}
if (Get-Command 'uv.exe' -CommandType Application -ErrorAction SilentlyContinue) {
    Stage 'Check: the existing uv executable. Preserve it if another version is installed.'
} else {
    Stage 'Add: pinned native uv in protected tooling storage and expose it for maintenance.'
}
Stage 'Check: ordinary uv tool, command, and managed Python storage.'
if ($NoModifyPath) {
    Stage 'Keep: your saved PATH unchanged. The steps to add the command directory follow the installation.'
} else {
    Stage "Add: uv's command directory to your user PATH, so new terminals find siteops. Pass -NoModifyPath to skip this."
}
if ($Replace) { Stage 'The selected build will explicitly replace or repair an existing Site Ops installation.' }
if (-not (Get-Command 'az.cmd', 'az.exe' -CommandType Application -ErrorAction SilentlyContinue)) {
    Stage 'Azure CLI was not found. Install it before deploying: https://aka.ms/installazurecli'
}
if ($EnrollSource) {
    if ($env:SITEOPS_REDACT_OUTPUT -eq '1') {
        Stage 'An explicitly selected source will be enrolled after installation.'
    } else {
        Stage "Source $EnrollSource will enroll $Repository with an expiring policy after installation."
    }
}
if ($DryRun) {
    Stage 'Preview only. No tools or content were downloaded.'
    return
}
$data = Join-Path $env:LOCALAPPDATA 'siteops'
# Check the existing storage before consent, so a refused data root stops first.
Require-PrivateDataRoot $data -NoCreate
if (-not $Yes) {
    if ([Console]::IsInputRedirected) {
        Fail 'In automation, pass -Yes after reviewing the changes.'
    }
    if ($EnrollSource -and -not $Yes) {
        if ((Read-Host 'Enroll this publisher as an approved source? [y/N]') -cnotin @('y', 'Y')) {
            Fail 'Source enrollment was not approved.'
        }
    }
    $answer = Read-Host 'Install missing tools and the selected Site Ops build? [y/N]'
    if ($answer -cnotin @('y', 'Y')) { Fail 'Installation was not approved.' }
}

Require-PrivateDataRoot $data
$staging = Join-Path $data 'install-staging'
Require-PrivateDataRoot $staging
foreach ($entry in Get-ChildItem -LiteralPath $staging -Force) {
    if ($entry.LastWriteTimeUtc -lt [DateTime]::UtcNow.AddHours(-24)) {
        # .NET deletes a link itself and never recurses through it.
        try {
            if ($entry.PSIsContainer) { [IO.Directory]::Delete($entry.FullName, $true) } else { [IO.File]::Delete($entry.FullName) }
        } catch [IO.IOException], [UnauthorizedAccessException] { }
    }
}
# Staging shares the cache volume, so retained downloads move into place without copying.
$download = Join-Path $staging ([guid]::NewGuid().ToString('N'))
Require-PrivateDataRoot $download
$callerTemp = @($env:TEMP, $env:TMP, $env:TMPDIR)
try {
    $temporary = Join-Path $download 'temp'
    Require-PrivateDataRoot $temporary
    $env:TEMP = $env:TMP = $env:TMPDIR = $temporary
    if (-not $commitSupplied) {
        $discoveryAssets = $download
        if ($ContentRelease) {
            $discoveryAssets = Join-Path $download 'reference'
            Require-PrivateDataRoot $discoveryAssets
        }
        foreach ($asset in @($discoverySubject, "$discoverySubject.attestation.jsonl")) {
            $limit = if ($asset.EndsWith('.attestation.jsonl')) { 2097152 } elseif (
                $asset -eq 'siteops-engine.json') { 16384 } else { 536870912 }
            $path = Join-Path $discoveryAssets $asset
            & $curl -q --fail --silent --show-error --location --proto '=https' --proto-redir '=https' `
                --tlsv1.2 --max-redirs 3 --max-time 180 --max-filesize $limit --output $path `
                ("https://github.com/$Repository/releases/download/$([uri]::EscapeDataString($Release))/$asset")
            $item = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
            if ($LASTEXITCODE -ne 0 -or -not $item -or $item.PSIsContainer -or
                $item.Length -lt 1 -or $item.Length -gt $limit -or
                ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                Fail 'The source discovery asset or proof is unavailable or oversized.'
            }
            try { Require-PrivateExecutablePath $path $discoveryAssets } catch {
                Fail 'The source discovery asset or proof is unavailable or oversized.'
            }
        }
        $SourceCommit = Find-SourceCommit (Join-Path $discoveryAssets $discoverySubject) $discoveryWorkflow
        Stage "Discovered source commit: $SourceCommit."
    }
    $engineRelease = $Release
    $engineCommit = $SourceCommit
    $engineRef = $SourceRef
    $engineCaller = $Caller
    $engineVersion = ''
    $referenceDownload = $null
    if ($ContentRelease) {
        $referenceId = Get-SelectionKey $Release $SourceCommit $SourceRef $Caller
        $referenceRoot = Join-Path $data 'engine-references'
        Require-PrivateDataRoot $referenceRoot
        $referenceCache = Join-Path $referenceRoot $referenceId
        $referenceAssets = $referenceCache
        if (Test-Path -LiteralPath $referenceCache) {
            Require-PrivateDataRoot $referenceCache
            if (@(Get-ChildItem -LiteralPath $referenceCache -Force).Count -ne 2) {
                Fail 'Retained engine reference bytes are incomplete. Inspect them before retrying.'
            }
            Stage "Rechecking the retained content release's engine selection."
        } elseif ($discoveryAssets) {
            $referenceDownload = $discoveryAssets
            $referenceAssets = $discoveryAssets
        } else {
            $referenceDownload = Join-Path $download 'reference'
            Require-PrivateDataRoot $referenceDownload
            $referenceAssets = $referenceDownload
            foreach ($asset in @('siteops-engine.json', 'siteops-engine.json.attestation.jsonl')) {
                $limit = if ($asset.EndsWith('.attestation.jsonl')) { 2097152 } else { 16384 }
                & $curl -q --fail --silent --show-error --location --proto '=https' --proto-redir '=https' `
                    --tlsv1.2 --max-redirs 3 --max-time 180 --max-filesize $limit `
                    --output (Join-Path $referenceAssets $asset) `
                    ("https://github.com/$Repository/releases/download/$Release/$asset")
                if ($LASTEXITCODE -ne 0) {
                    Fail "The content release's signed engine reference is unavailable. Use that release's explicit engine installation instructions."
                }
            }
        }
        foreach ($asset in @('siteops-engine.json', 'siteops-engine.json.attestation.jsonl')) {
            $path = Join-Path $referenceAssets $asset
            Require-PrivateExecutablePath $path $referenceAssets
            $length = (Get-Item -LiteralPath $path).Length
            $limit = if ($asset.EndsWith('.attestation.jsonl')) { 2097152 } else { 16384 }
            if ($length -lt 1 -or $length -gt $limit) { Fail 'The engine reference or proof is empty or oversized.' }
        }
        Stage "Checking the content release's engine reference."
        $referencePath = Join-Path $referenceAssets 'siteops-engine.json'
        Verify-ReleaseAsset $referencePath $SourceCommit $SourceRef $Caller '_release-candidate.yaml'
        $selectedEngine = Read-EngineReference $referencePath $Release $SourceCommit $SourceRef $Caller
        $engineRelease = $selectedEngine.Release
        $engineCommit = $selectedEngine.Commit
        $engineRef = $selectedEngine.SourceRef
        $engineCaller = $selectedEngine.Caller
        $engineVersion = $selectedEngine.Version
        Stage "Selected engine: $engineVersion from $engineRelease ($engineCommit)."
    }
    $base = 'https://github.com/' + $Repository + '/releases/download/' +
        [uri]::EscapeDataString($engineRelease) + '/'
    $cacheId = Get-SelectionKey $engineRelease $engineCommit $engineRef $engineCaller
    $cache = Join-Path $data ("install-downloads\" + $cacheId)
    $cacheRoot = Join-Path $data 'install-downloads'
    Require-PrivateDataRoot $cacheRoot
    $assets = $download
    if (Test-Path -LiteralPath $cache) {
        Require-PrivateDataRoot $cache
        $node = Get-Item -LiteralPath $cache -Force
        if (-not $node.PSIsContainer -or
            ($node.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0 -or
            @(Get-ChildItem -LiteralPath $cache -Force).Count -ne 2) {
            Fail 'Retained release bytes have an unsupported path or inventory.'
        }
        $assets = $cache
        Stage 'Rechecking the retained release without downloading its assets.'
    } elseif (-not $discoveryAssets -or $ContentRelease) {
        foreach ($asset in @('siteops-install.zip', 'siteops-install.zip.attestation.jsonl')) {
            $limit = if ($asset.EndsWith('.attestation.jsonl')) { 2097152 } else { 536870912 }
            Stage "Downloading $asset anonymously."
            & $curl -q --fail --silent --show-error --location --proto '=https' --proto-redir '=https' `
                --tlsv1.2 --max-redirs 3 --max-time 180 --max-filesize $limit `
                --output (Join-Path $download $asset) ($base + $asset)
            if ($LASTEXITCODE -ne 0 -or
                -not (Test-Path -LiteralPath (Join-Path $download $asset) -PathType Leaf) -or
                (Get-Item -LiteralPath (Join-Path $download $asset)).Length -gt $limit) {
                Fail 'A release asset could not be downloaded within its byte limit.'
            }
        }
    }
    $archive = Join-Path $assets 'siteops-install.zip'
    foreach ($asset in @($archive, "$archive.attestation.jsonl")) {
        $item = Get-Item -LiteralPath $asset -Force -ErrorAction SilentlyContinue
        $limit = if ($asset.EndsWith('.attestation.jsonl')) { 2097152 } else { 536870912 }
        if (-not $item -or $item.PSIsContainer -or $item.Length -lt 1 -or $item.Length -gt $limit -or
            ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            Fail 'The retained release bytes are unavailable or oversized.'
        }
        Require-PrivateExecutablePath $asset $assets
    }
    if ($ContentRelease -and (
        (Get-Item -LiteralPath $archive).Length -ne $selectedEngine.BundleSize -or
        (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant() -cne $selectedEngine.BundleSha -or
        (Get-Item -LiteralPath "$archive.attestation.jsonl").Length -ne $selectedEngine.ProofSize -or
        (Get-FileHash -LiteralPath "$archive.attestation.jsonl" -Algorithm SHA256).Hash.ToLowerInvariant() -cne $selectedEngine.ProofSha)) {
        Fail 'The engine bundle or proof differs from the signed content selection.'
    }
    Stage "Checking the bundle's source, signer, caller, and runner."
    Verify-ReleaseAsset $archive $engineCommit $engineRef $engineCaller '_siteops-distribution.yaml'
    $bundleId = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant()
    $installerHelper = Get-InstallerHelper $archive $download $engineVersion
    Require-PrivateExecutablePath $installerHelper $download
    $root = Join-Path $data 'bundles'
    Require-PrivateDataRoot $root
    $bundle = Join-Path $root $bundleId
    # Create the retained bundle as the user. An elevated helper would otherwise assign it to Administrators.
    Require-PrivateDataRoot $bundle
    $script:UvCacheDir = Join-Path $download 'uv-cache'
    Ensure-UvStorage $script:UvCacheDir
    foreach ($name in @('UV_TOOL_DIR', 'UV_TOOL_BIN_DIR', 'UV_PYTHON_INSTALL_DIR')) {
        $override = [Environment]::GetEnvironmentVariable($name)
        if ($override) { Ensure-UvStorage $override }
    }
    $uv = Select-Uv $data $download $curl
    $toolDirectory = Invoke-Uv $uv @('tool', 'dir')
    $commandDirectory = Invoke-Uv $uv @('tool', 'dir', '--bin')
    $pythonDirectory = Invoke-Uv $uv @('python', 'dir')
    Ensure-UvStorage $toolDirectory
    Ensure-UvStorage $commandDirectory
    Ensure-UvStorage $pythonDirectory
    $expectedCommand = Join-Path $commandDirectory 'siteops.exe'
    $toolHome = Join-Path $toolDirectory 'siteops'
    if (Test-Path -LiteralPath $expectedCommand) {
        Require-PrivateExecutablePath $expectedCommand $commandDirectory
        if (-not (Test-Path -LiteralPath $toolHome)) {
            Fail 'The exposed command belongs to another installation. Remove it with its original manager.'
        }
    }
    $python = Select-ManagedPython $uv $pythonDirectory $toolDirectory
    if (Test-Path -LiteralPath $toolHome) {
        Require-PrivateRuntimeTree $toolHome $toolDirectory (Join-Path $toolHome 'Scripts\python.exe')
    }
    $mode = if ($Replace) { 'replace' } else { 'install' }
    $installed = Check-Payload @($mode, $archive, $bundle, $Repository, $engineCommit,
        $engineRef, $uv, $toolDirectory, $commandDirectory)
    $version = $installed.version
    if ($engineVersion -and $version -cne $engineVersion) {
        Fail 'The installed version differs from the signed content selection.'
    }
    Require-PrivateDataRoot $bundle
    $expectedTarget = Join-Path $toolHome 'Scripts\siteops.exe'
    Require-PrivateExecutablePath $expectedTarget $toolDirectory
    Require-PrivateExecutablePath $expectedCommand $commandDirectory
    # The admitted command runs by its exact path, so this session's PATH stays unchanged.
    $observed = Invoke-Tool {
        $ErrorActionPreference = 'Continue'
        & $expectedCommand --version 2>$null
    }
    if ($LASTEXITCODE -ne 0 -or $observed -cne "siteops $version") {
        Fail 'The exposed siteops command does not match the selected build.'
    }
    Stage "Command directory: $commandDirectory."
    # The PATH steps only advise after a completed installation, so a failed check reports itself and continues.
    $pathState = if ($NoModifyPath) { 'kept' } else {
        try { Save-CommandDirectory $uv $commandDirectory } catch { 'unchecked' }
    }
    if ($pathState -ceq 'added') {
        Stage 'Saved the command directory to your user PATH. Open a new terminal to use siteops.'
    } elseif ($pathState -ceq 'present') {
        Stage 'Your user PATH already includes the command directory.'
    } else {
        if ($pathState -ceq 'kept') {
            Stage 'Your saved PATH is unchanged.'
        } elseif ($pathState -ceq 'literal') {
            Stage 'Your user PATH is unchanged because it is saved as plain text that contains %, and saving it with uv would expand those names.'
        } elseif ($pathState -ceq 'directory') {
            Stage 'Your user PATH is unchanged because the command directory contains %, which a saved PATH can expand.'
        } elseif ($pathState -ceq 'unchanged') {
            Stage 'Your user PATH is unchanged because uv found the directory text inside another entry and saved nothing.'
        } elseif ($pathState -ceq 'unchecked') {
            Stage 'Your user PATH could not be checked.'
        } else {
            Stage 'Your user PATH could not be updated.'
        }
        Write-PathSteps $uv $commandDirectory -WithoutUv:($pathState -cin @('literal', 'directory', 'unchanged'))
    }
    $earlier = $null
    try { $earlier = Find-EarlierSiteOps $commandDirectory } catch {
        Stage 'Your saved PATH could not be checked for another siteops that new terminals might run first.'
    }
    if ($earlier) {
        Stage "Warning: new terminals run $earlier instead of this installation. Remove that command with the tool that installed it, for example pip uninstall siteops."
    }
    Stage 'For native removal, run uv tool uninstall siteops.'
    if ($EnrollSource) {
        Invoke-Tool { & $expectedCommand source enroll $EnrollSource --source "github:$Repository" }
        if ($LASTEXITCODE -ne 0) { Fail 'The approved source could not be enrolled.' }
    }
    if ($assets -eq $download) {
        if (Test-Path -LiteralPath $cache) {
            Fail 'The retained release location changed during installation. Inspect it before retrying.'
        }
        Require-PrivateDataRoot $cache
        foreach ($name in @('siteops-install.zip', 'siteops-install.zip.attestation.jsonl')) {
            try {
                [IO.File]::Move((Join-Path $download $name), (Join-Path $cache $name))
            } catch [IO.IOException] {
                Fail 'The retained release bytes could not be moved without replacing existing files.'
            }
        }
    }
    if ($referenceDownload) {
        if (Test-Path -LiteralPath $referenceCache) {
            Fail 'The engine reference cache changed during installation. Inspect it before retrying.'
        }
        Require-PrivateDataRoot $referenceCache
        foreach ($name in @('siteops-engine.json', 'siteops-engine.json.attestation.jsonl')) {
            try {
                [IO.File]::Move((Join-Path $referenceDownload $name), (Join-Path $referenceCache $name))
            } catch [IO.IOException] {
                Fail 'The verified engine reference could not be retained without replacing existing files.'
            }
        }
    }
    if ($EnrollSource) {
        if ($env:SITEOPS_REDACT_OUTPUT -eq '1') {
            Stage "Installed Site Ops $version with an approved source. Authenticate to Azure separately."
        } else {
            Stage "Installed Site Ops $version with approved source $EnrollSource. Authenticate to Azure separately."
        }
    } else {
        Stage "Installed Site Ops $version. Next, authenticate to Azure and enroll a content source, for example siteops source enroll official."
    }
}
finally {
    $env:TEMP, $env:TMP, $env:TMPDIR = $callerTemp
    if (Test-Path -LiteralPath $download) {
        Remove-Item -LiteralPath $download -Recurse -Force
    }
}
}

# The caller's session changes only inside the try below, and its finally gives back the modules
# and exit status that the session had, however the run ends.
$private:modules = @('Microsoft.PowerShell.Utility', 'Microsoft.PowerShell.Management' | Where-Object {
    -not (Get-Module -Name $_)
})
$private:status = $ExecutionContext.SessionState.PSVariable.Get('global:LASTEXITCODE')
$private:status = if ($status) { @{ Value = $status.Value } }
# A refused option ends the run, as it did when the script bound the options itself.
$ErrorActionPreference = 'Stop'
try {
    # Imported by path for this script alone, so PowerShell neither searches the module path for
    # these commands nor adds them to the caller's session.
    Import-Module "$PSHOME\Modules\Microsoft.PowerShell.Utility\Microsoft.PowerShell.Utility.psd1" -Scope Local
    Import-Module "$PSHOME\Modules\Microsoft.PowerShell.Management\Microsoft.PowerShell.Management.psd1" -Scope Local
    # Splatting $args passes each option by name, except that it separates a value written as
    # -Name:value from its name, which would turn -Yes:$false into -Yes. Such values go by name
    # instead. Windows PowerShell -File drops the colon before this point, so there the value is
    # left over, and Install-SiteOps refuses it. An option given twice, in any form or by an
    # abbreviation, is refused as binding the options directly refused it. As binding does, a name
    # resolves among the installation's own options first, so -D is -DryRun rather than ambiguous
    # with -Debug, and among the common parameters and their aliases, such as -ea, only after.
    $private:named = @{}
    $private:arguments = @()
    $private:given = @{}
    $private:common = @([Management.Automation.Cmdlet]::CommonParameters) + @([Management.Automation.Cmdlet]::OptionalCommonParameters)
    $private:declared = @((Get-Command Install-SiteOps).Parameters.Values)
    $private:groups = @(@($declared | Where-Object { $common -notcontains $_.Name }), @($declared | Where-Object { $common -contains $_.Name }))
    for ($private:index = 0; $index -lt $args.Count; $index++) {
        $private:parameter = if ($null -ne $args[$index]) { $args[$index].PSObject.Properties['<CommandParameterName>'] }
        if ($parameter) {
            $private:written = [string]$parameter.Value
            $private:option = $written
            foreach ($private:group in $groups) {
                $private:exact = @($group | Where-Object { $_.Name -eq $written -or $_.Aliases -contains $written })
                $private:prefixed = @($group | Where-Object { $_.Name.StartsWith($written, [StringComparison]::OrdinalIgnoreCase) })
                if ($exact.Count) { $option = $exact[0].Name } elseif ($prefixed.Count -eq 1) { $option = $prefixed[0].Name }
                # A name that matches here, or matches several, is not looked up any further.
                if ($exact.Count -or $prefixed.Count) { break }
            }
            if ($given.ContainsKey($option)) {
                throw "Cannot bind parameter because parameter '$option' is specified more than once."
            }
            $given[$option] = $true
        }
        if ($parameter -and $index + 1 -lt $args.Count -and
            ($args[$index].EndsWith(':') -or $args[$index + 1] -is [bool])) {
            $named[$parameter.Value] = $args[$index + 1]
            $index++
        } else {
            $arguments += , $args[$index]
        }
    }
    Install-SiteOps @arguments @named
} finally {
    if ($status) {
        $global:LASTEXITCODE = $status.Value
    } elseif ($ExecutionContext.SessionState.PSVariable.Get('global:LASTEXITCODE')) {
        $ExecutionContext.SessionState.PSVariable.Remove('global:LASTEXITCODE')
    }
    if ($modules.Count) { Remove-Module -Name $modules -ErrorAction Ignore }
}
