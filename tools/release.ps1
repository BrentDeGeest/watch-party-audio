# Publishes a new version to GitHub: bumps app/version.py, commits, tags, pushes,
# builds WatchPartyAudio.zip and uploads it as a GitHub release.
# Every installed copy then sees it under "Check for updates".
#
#   .\tools\release.ps1 1.0.1 "Fixed crackling on Bluetooth"
#
# Needs: git and the GitHub CLI (gh), logged in.

$ErrorActionPreference = 'Stop'
if ($args.Count -lt 1) { throw 'Usage: .\tools\release.ps1 <version> "<what changed>"' }
$Version = $args[0].TrimStart('v')
$Notes = if ($args.Count -ge 2) { $args[1] } else { "Version $Version" }
if ($Version -notmatch '^\d+\.\d+\.\d+$') { throw 'Version must look like 1.2.3' }

$root = Split-Path $PSScriptRoot -Parent
Set-Location $root
if (git status --porcelain) { throw 'Commit or stash your changes first.' }

# 1. version number
$vf = Join-Path $root 'app\version.py'
$text = Get-Content $vf -Raw
if ($text -notmatch "VERSION = `"$([regex]::Escape($Version))`"") {
    $text = $text -replace 'VERSION = ".*?"', "VERSION = `"$Version`""
    [IO.File]::WriteAllText($vf, $text)
    git add app/version.py
    git commit -q -m "Release v$Version"
}

# 2. tag and push
git tag -a "v$Version" -m $Notes
git push -q
git push -q origin "v$Version"

# 3. build the zip
$dist = Join-Path $root 'dist'
if (Test-Path $dist) { Remove-Item -Recurse -Force $dist }
$pkg = Join-Path $dist 'WatchPartyAudio'
New-Item -ItemType Directory -Force -Path $pkg | Out-Null
foreach ($f in @('app', 'install.ps1', 'Install.bat', 'requirements.txt', 'README.md', 'LICENSE')) {
    Copy-Item -Recurse (Join-Path $root $f) $pkg
}
Get-ChildItem $pkg -Recurse -Directory -Filter '__pycache__' | Remove-Item -Recurse -Force
$zip = Join-Path $dist 'WatchPartyAudio.zip'
Compress-Archive -Path $pkg -DestinationPath $zip

# 4. GitHub release
gh release create "v$Version" $zip --title "Watch Party Audio $Version" --notes $Notes
Write-Host "Released v$Version."
