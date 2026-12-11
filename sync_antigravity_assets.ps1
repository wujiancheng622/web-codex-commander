<#
.SYNOPSIS
  Sync Antigravity desktop plugin (codex-commander) and local skill
  (antigravity-codex-commander) between this Git repository and live user directories.

.EXAMPLE
  # Pull latest live edits from %USERPROFILE% into this Git repo before committing:
  .\sync_antigravity_assets.ps1 -Direction pull

.EXAMPLE
  # Deploy committed versions from this Git repo to live %USERPROFILE% (keeps data\prefs.json):
  .\sync_antigravity_assets.ps1 -Direction deploy
#>
param(
    [ValidateSet('pull', 'deploy')]
    [string]$Direction = 'pull'
)

$ErrorActionPreference = 'Stop'
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path

$Pairs = @(
    @{
        Name   = 'codex-commander plugin'
        Live   = Join-Path $env:USERPROFILE '.gemini\config\plugins\codex-commander'
        Repo   = Join-Path $RepoRoot 'antigravity-plugin\codex-commander'
        ExDirs = @('__pycache__', 'data', 'node_modules')
    },
    @{
        Name   = 'antigravity-codex-commander skill'
        Live   = Join-Path $env:USERPROFILE '.agents\skills\antigravity-codex-commander'
        Repo   = Join-Path $RepoRoot 'skills\antigravity-codex-commander'
        ExDirs = @('__pycache__')
    }
)

foreach ($p in $Pairs) {
    $src = if ($Direction -eq 'pull') { $p.Live } else { $p.Repo }
    $dst = if ($Direction -eq 'pull') { $p.Repo } else { $p.Live }
    if (-not (Test-Path $src)) {
        Write-Warning "Skipped $($p.Name): source not found ($src)"
        continue
    }
    New-Item -ItemType Directory -Force -Path $dst | Out-Null
    $args = @($src, $dst, '/MIR', '/NFL', '/NDL', '/NJH', '/NJS', '/XF', '*.pyc')
    if ($p.ExDirs.Count -gt 0) {
        $args += '/XD'
        $args += $p.ExDirs
    }
    & robocopy @args | Out-Null
    if ($LASTEXITCODE -ge 8) {
        throw "robocopy failed ($LASTEXITCODE) for $($p.Name)"
    }
    Write-Host "[OK] $Direction $($p.Name): $src -> $dst"
}
