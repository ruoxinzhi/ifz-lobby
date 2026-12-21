[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[a-z0-9][a-z0-9_-]{0,63}$')]
    [string]$Node,

    [string]$Root,
    [string]$PythonPath,

    [switch]$NoAutostart,
    [switch]$DryRun,
    [switch]$Json
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Test-IfzPython {
    param([string]$Executable)

    if ([string]::IsNullOrWhiteSpace($Executable) -or -not (Test-Path -LiteralPath $Executable)) {
        return $false
    }
    try {
        & $Executable -I -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" *> $null
        return $LASTEXITCODE -eq 0
    }
    catch {
        return $false
    }
}

function Find-IfzPython {
    param([string]$Preferred)

    if ($Preferred) {
        if (Test-Path -LiteralPath $Preferred) {
            $resolvedPreferred = (Resolve-Path -LiteralPath $Preferred).Path
            if (Test-IfzPython $resolvedPreferred) {
                return $resolvedPreferred
            }
        }
        else {
            $preferredCommand = Get-Command $Preferred -ErrorAction SilentlyContinue
            if ($preferredCommand -and (Test-IfzPython $preferredCommand.Source)) {
                return $preferredCommand.Source
            }
        }
    }

    $py = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($py) {
        foreach ($selector in @("-3.13", "-3.12", "-3.11", "-3")) {
            try {
                $resolved = & $py.Source $selector -c "import sys; print(sys.executable)" 2>$null
                if ($LASTEXITCODE -eq 0 -and (Test-IfzPython ([string]$resolved))) {
                    return (Resolve-Path -LiteralPath ([string]$resolved)).Path
                }
            }
            catch {
            }
        }
    }

    foreach ($name in @("python.exe", "python3.exe", "python")) {
        $command = Get-Command $name -ErrorAction SilentlyContinue
        if ($command -and (Test-IfzPython $command.Source)) {
            return $command.Source
        }
    }

    $patterns = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python3*\python.exe"),
        (Join-Path $env:ProgramFiles "Python3*\python.exe")
    )
    foreach ($pattern in $patterns) {
        foreach ($candidate in (Get-ChildItem -Path $pattern -ErrorAction SilentlyContinue | Sort-Object FullName -Descending)) {
            if (Test-IfzPython $candidate.FullName) {
                return $candidate.FullName
            }
        }
    }
    return $null
}

function Test-IfzAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Install-IfzPython {
    if (-not (Test-IfzAdministrator)) {
        throw "Administrator rights are required to install Python or the boot task. Reopen PowerShell as Administrator, or pass -PythonPath with an existing Python 3.11+ installation."
    }

    $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
    if ($winget) {
        $wingetSucceeded = $false
        try {
            & $winget.Source install --id Python.Python.3.12 --exact --silent `
                --scope machine --accept-package-agreements --accept-source-agreements
            $wingetSucceeded = $LASTEXITCODE -eq 0
        }
        catch {
            $wingetSucceeded = $false
        }
        if ($wingetSucceeded) {
            $found = Find-IfzPython ""
            if ($found) {
                return $found
            }
        }
    }

    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $installer = Join-Path ([IO.Path]::GetTempPath()) ("ifz-python-" + [Guid]::NewGuid().ToString("N") + ".exe")
    try {
        Invoke-WebRequest -UseBasicParsing `
            -Uri "https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe" `
            -TimeoutSec 120 `
            -OutFile $installer
        $signature = Get-AuthenticodeSignature -LiteralPath $installer
        if ($signature.Status -ne "Valid" -or $signature.SignerCertificate.Subject -notmatch "Python Software Foundation") {
            throw "Downloaded Python installer did not have a valid Python Software Foundation signature."
        }
        $process = Start-Process -FilePath $installer -Wait -PassThru -ArgumentList @(
            "/quiet",
            "InstallAllUsers=1",
            "PrependPath=1",
            "Include_launcher=1",
            "Include_test=0"
        )
        if ($process.ExitCode -ne 0) {
            throw "Python installer failed with exit code $($process.ExitCode)."
        }
    }
    finally {
        Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue
    }

    $found = Find-IfzPython ""
    if (-not $found) {
        throw "Python 3.12 was installed but the interpreter could not be located. Open a new PowerShell window and run this script again."
    }
    return $found
}

function Get-IfzPublishedCommit {
    $repository = "ruoxinzhi/ifz-lobby"
    $channel = "main"
    try {
        $headers = @{
            "User-Agent" = "IFZ-Bootstrap/1"
            "Accept" = "application/vnd.github+json"
        }
        $pointer = Invoke-RestMethod `
            -Uri "https://api.github.com/repos/$repository/git/ref/heads/$channel" `
            -Headers $headers -TimeoutSec 30
        $candidate = [string]$pointer.object.sha
        if ($candidate -match '^[0-9a-f]{40}$') {
            return $candidate
        }
    }
    catch {
    }

    foreach ($gitName in @("git.exe", "git")) {
        $git = Get-Command $gitName -ErrorAction SilentlyContinue
        if (-not $git) {
            continue
        }
        $lines = @(& $git.Source ls-remote "https://github.com/$repository.git" "refs/heads/$channel" 2>$null)
        if ($LASTEXITCODE -eq 0 -and $lines.Count -gt 0) {
            $parts = ([string]$lines[0]).Trim() -split '\s+'
            if ($parts.Count -ge 2 -and $parts[0] -match '^[0-9a-f]{40}$' -and
                $parts[1] -eq "refs/heads/$channel") {
                return $parts[0]
            }
        }
    }

    $client = New-Object System.Net.Http.HttpClient
    $response = $null
    try {
        $response = $client.GetAsync(
            "https://github.com/$repository.git/info/refs?service=git-upload-pack"
        ).GetAwaiter().GetResult()
        if (-not $response.IsSuccessStatusCode) {
            throw "Git reference advertisement returned HTTP $([int]$response.StatusCode)."
        }
        $bytes = $response.Content.ReadAsByteArrayAsync().GetAwaiter().GetResult()
        if ($bytes.Length -gt 65536) {
            throw "Git reference advertisement exceeded its size limit."
        }
        $offset = 0
        $commit = ""
        while ($offset -lt $bytes.Length) {
            if ($offset + 4 -gt $bytes.Length) {
                throw "Truncated Git reference packet."
            }
            $hex = [Text.Encoding]::ASCII.GetString($bytes, $offset, 4)
            $size = [Convert]::ToInt32($hex, 16)
            if ($size -eq 0) {
                $offset += 4
                continue
            }
            if ($size -lt 4 -or $offset + $size -gt $bytes.Length) {
                throw "Invalid Git reference packet size."
            }
            $text = [Text.Encoding]::ASCII.GetString($bytes, $offset + 4, $size - 4)
            $line = ($text -split "`n", 2)[0]
            $line = ($line -split "`0", 2)[0]
            $offset += $size
            if ($line.Length -ge 41 -and $line.Substring(41) -eq "refs/heads/$channel") {
                if ($commit -or $line.Substring(40, 1) -ne " ") {
                    throw "Ambiguous Git publication reference."
                }
                $commit = $line.Substring(0, 40)
            }
        }
        if ($commit -notmatch '^[0-9a-f]{40}$') {
            throw "The current source commit was not found."
        }
        return $commit
    }
    finally {
        if ($response) {
            $response.Dispose()
        }
        $client.Dispose()
    }
}

function Install-IfzHelpers {
    param(
        [string]$Python,
        [string]$Destination
    )

    $repository = "ruoxinzhi/ifz-lobby"
    $commit = Get-IfzPublishedCommit
    $archive = Join-Path $Destination "published-helpers.zip"
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    try {
        Invoke-WebRequest -UseBasicParsing `
            -Uri "https://codeload.github.com/$repository/zip/$commit" `
            -TimeoutSec 120 -OutFile $archive
        if ((Get-Item -LiteralPath $archive).Length -gt 8MB) {
            throw "Published helper archive exceeded its size limit."
        }

        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $bundle = [IO.Compression.ZipFile]::OpenRead($archive)
        try {
            $total = 0L
            foreach ($relative in @(
                "deploy/provision.py",
                "deploy/release.py",
                "deploy/install_release.py",
                "config/nodes.json"
            )) {
                $entries = @(
                    foreach ($entry in $bundle.Entries) {
                        $slash = $entry.FullName.IndexOf("/")
                        if ($slash -ge 0 -and $entry.FullName.Substring($slash + 1) -ceq $relative) {
                            $entry
                        }
                    }
                )
                if ($entries.Count -ne 1 -or $entries[0].Length -gt 2MB) {
                    throw "Published helper is missing or invalid: $relative"
                }
                $total += $entries[0].Length
                if ($total -gt (2MB * 4)) {
                    throw "Published helpers exceeded their total size limit."
                }

                $target = Join-Path $Destination ($relative.Replace("/", "\"))
                [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target)) | Out-Null
                $sourceStream = $entries[0].Open()
                $targetStream = [IO.File]::Open(
                    $target, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None
                )
                try {
                    $sourceStream.CopyTo($targetStream)
                }
                finally {
                    $targetStream.Dispose()
                    $sourceStream.Dispose()
                }
            }
        }
        finally {
            $bundle.Dispose()
        }
    }
    finally {
        Remove-Item -LiteralPath $archive -Force -ErrorAction SilentlyContinue
    }

    $validator = @'
import json
from pathlib import Path
import sys

root = Path(sys.argv[1])
for relative in (
    "deploy/provision.py",
    "deploy/release.py",
    "deploy/install_release.py",
):
    compile((root / relative).read_bytes(), relative, "exec")
config = json.loads((root / "config/nodes.json").read_text(encoding="utf-8"))
if not isinstance(config, dict):
    raise ValueError("invalid published node configuration")
'@
    $validator | & $Python -I -B - $Destination
    if ($LASTEXITCODE -ne 0) {
        throw "Downloaded deployment helpers failed validation."
    }
}

function Resolve-IfzProvision {
    param([string]$Python)

    $localProvision = Join-Path $PSScriptRoot "provision.py"
    $localRelease = Join-Path $PSScriptRoot "release.py"
    $localInstaller = Join-Path $PSScriptRoot "install_release.py"
    $localConfig = Join-Path (Split-Path $PSScriptRoot -Parent) "config\nodes.json"
    if ((Test-Path -LiteralPath $localProvision) -and
        (Test-Path -LiteralPath $localRelease) -and
        (Test-Path -LiteralPath $localInstaller) -and
        (Test-Path -LiteralPath $localConfig)) {
        return [pscustomobject]@{
            Provision = $localProvision
            TemporaryRoot = $null
        }
    }

    $temporaryRoot = Join-Path ([IO.Path]::GetTempPath()) (
        "ifz-bootstrap-" + [Guid]::NewGuid().ToString("N")
    )
    [IO.Directory]::CreateDirectory($temporaryRoot) | Out-Null
    try {
        Install-IfzHelpers -Python $Python -Destination $temporaryRoot
    }
    catch {
        Remove-Item -LiteralPath $temporaryRoot -Recurse -Force -ErrorAction SilentlyContinue
        throw
    }
    return [pscustomobject]@{
        Provision = Join-Path $temporaryRoot "deploy\provision.py"
        TemporaryRoot = $temporaryRoot
    }
}

$python = Find-IfzPython $PythonPath
if (-not $python) {
    if ($DryRun) {
        throw "Python 3.11 or newer was not found. A normal run would install Python 3.12."
    }
    $python = Install-IfzPython
}

$helper = Resolve-IfzProvision -Python $python
$provision = $helper.Provision

$arguments = @("-u", "-B", $provision, "--node", $Node, "--platform", "windows", "--python", $python)
if ($Root) {
    $arguments += @("--root", $Root)
}
if ($NoAutostart) {
    $arguments += "--no-autostart"
}
if ($DryRun) {
    $arguments += "--dry-run"
}
if ($Json) {
    $arguments += "--json"
}

$exitCode = 1
try {
    & $python @arguments
    if ($null -ne $LASTEXITCODE) {
        $exitCode = $LASTEXITCODE
    }
}
finally {
    if ($helper.TemporaryRoot) {
        Remove-Item -LiteralPath $helper.TemporaryRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
exit $exitCode
