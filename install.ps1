# Watch Party Audio: installer, updater and uninstaller.
#
#   Install or update:  double-click Install.bat (or run this script)
#   From the internet:  powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/BrentDeGeest/watch-party-audio/main/install.ps1 | iex"
#   Uninstall:          powershell -ExecutionPolicy Bypass -File install.ps1 -Uninstall
#
# Installs to %LOCALAPPDATA%\Programs\Watch Party Audio (no admin needed),
# makes Start menu and Desktop shortcuts, and starts the app.
# Your settings live in %APPDATA%\WatchPartyAudio and survive updates.

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$Repo = 'BrentDeGeest/watch-party-audio'
$AppName = 'Watch Party Audio'
$Port = 8790
$Dest = Join-Path $env:LOCALAPPDATA 'Programs\Watch Party Audio'
$StartMenuLnk = Join-Path ([Environment]::GetFolderPath('Programs')) "$AppName.lnk"
$DesktopLnk = Join-Path ([Environment]::GetFolderPath('Desktop')) "$AppName.lnk"

$Source = $null; $Quiet = $false; $Uninstall = $false
for ($i = 0; $i -lt $args.Count; $i++) {
    switch ($args[$i]) {
        '-Source' { $i++; $Source = $args[$i] }
        '-Quiet' { $Quiet = $true }
        '-Uninstall' { $Uninstall = $true }
    }
}

function Say($msg) { Write-Host "  $msg" }
function Finish($code) {
    if (-not $Quiet) { Write-Host ''; Read-Host '  Press Enter to close' | Out-Null }
    exit $code
}
function Stop-RunningApp {
    # The app and its guard first give Windows its speakers back; only then may their files go.
    function Get-AppProcess($file) {
        Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
            Where-Object { $_.CommandLine -and $_.CommandLine.Contains((Join-Path $Dest "app\$file")) }
    }
    try { Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:$Port/api/quit" -TimeoutSec 5 | Out-Null } catch {}
    for ($n = 0; $n -lt 60; $n++) {
        $main = @(Get-AppProcess 'main.py'); $guard = @(Get-AppProcess 'guard.py')
        if (-not $main -and -not $guard) { return }
        if ($n -eq 30) { $main | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue } }
        Start-Sleep -Milliseconds 500
    }
    if ($main -or $guard) { throw 'Watch Party Audio is still running. Close it and try again.' }
}

Write-Host ''
Write-Host "  $AppName"
Write-Host '  ------------------'

try {
    if ($Uninstall) {
        Stop-RunningApp
        foreach ($p in @($Dest, $StartMenuLnk, $DesktopLnk)) { if (Test-Path $p) { Remove-Item -Recurse -Force $p } }
        Say 'Removed. Your settings are still in %APPDATA%\WatchPartyAudio (delete that folder too if you want).'
        Finish 0
    }

    # 1. Get the app files: next to this script, from -Source, or the latest GitHub release.
    if (-not $Source) {
        if ($PSScriptRoot -and (Test-Path (Join-Path $PSScriptRoot 'app\main.py'))) {
            $Source = $PSScriptRoot
        } else {
            Say 'Downloading the latest version...'
            $rel = Invoke-RestMethod "https://api.github.com/repos/$Repo/releases/latest" -Headers @{ 'User-Agent' = 'WatchPartyAudio-installer' }
            $asset = $rel.assets | Where-Object { $_.name -like '*.zip' } | Select-Object -First 1
            $url = if ($asset) { $asset.browser_download_url } else { $rel.zipball_url }
            $tmp = Join-Path $env:TEMP ('wpa-' + [guid]::NewGuid().ToString('N'))
            New-Item -ItemType Directory -Path $tmp | Out-Null
            $zip = Join-Path $tmp 'wpa.zip'
            Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing -Headers @{ 'User-Agent' = 'WatchPartyAudio-installer' }
            Expand-Archive -Path $zip -DestinationPath (Join-Path $tmp 'x')
            $main = Get-ChildItem (Join-Path $tmp 'x') -Recurse -Filter 'main.py' | Where-Object { $_.Directory.Name -eq 'app' } | Select-Object -First 1
            if (-not $main) { throw 'The download did not contain the app.' }
            $Source = $main.Directory.Parent.FullName
        }
    }
    $Source = (Resolve-Path $Source).Path

    # 2. Python 3.10 or newer
    function Test-Py($exe) {
        if (-not $exe -or -not (Test-Path $exe)) { return $false }
        if ($exe -like '*WindowsApps*') { return $false }  # the Microsoft Store stub, not a real Python
        try { return ((& $exe -c 'import sys; print(sys.version_info >= (3, 10))' 2>$null) -eq 'True') } catch { return $false }
    }
    function Find-Python {
        $found = @()
        if (Get-Command py -ErrorAction SilentlyContinue) {
            try { $found += (& py -3 -c 'import sys; print(sys.executable)' 2>$null) } catch {}
        }
        $cmd = Get-Command python -ErrorAction SilentlyContinue
        if ($cmd) { $found += $cmd.Source }
        $found += Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe" -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | ForEach-Object FullName
        foreach ($f in $found) { if (Test-Py $f) { return $f } }
        return $null
    }
    $python = Find-Python
    if (-not $python) {
        Say 'Python not found. Installing Python 3.13 (this takes a minute)...'
        if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
            throw 'Please install Python 3.13 from https://www.python.org/downloads/ and run this installer again.'
        }
        winget install -e --id Python.Python.3.13 --scope user --silent --accept-package-agreements --accept-source-agreements | Out-Null
        $python = Find-Python
        if (-not $python) { throw 'Python installed, but it was not found. Restart the PC and run this installer again.' }
    }
    $pythonw = Join-Path (Split-Path $python) 'pythonw.exe'
    if (-not (Test-Path $pythonw)) { $pythonw = $python }
    Say "Using Python: $python"

    # 3. Libraries
    Say 'Installing audio libraries...'
    & $python -m pip install --user --disable-pip-version-check -q -r (Join-Path $Source 'requirements.txt')
    if ($LASTEXITCODE -ne 0) { throw 'Installing the Python libraries failed (see above).' }

    # 4. Copy the app (stop the running one first)
    Stop-RunningApp
    Say "Copying to $Dest"
    if (Test-Path (Join-Path $Dest 'app')) { Remove-Item -Recurse -Force (Join-Path $Dest 'app') }
    New-Item -ItemType Directory -Force -Path $Dest | Out-Null
    Copy-Item -Recurse -Force (Join-Path $Source 'app') $Dest
    foreach ($f in @('install.ps1', 'Install.bat', 'requirements.txt', 'README.md', 'LICENSE')) {
        $p = Join-Path $Source $f
        if (Test-Path $p) { Copy-Item -Force $p $Dest }
    }
    Get-ChildItem $Dest -Recurse -Directory -Filter '__pycache__' | Remove-Item -Recurse -Force

    # 5. Shortcuts
    $main = Join-Path $Dest 'app\main.py'
    $shell = New-Object -ComObject WScript.Shell
    foreach ($lnk in @($StartMenuLnk, $DesktopLnk)) {
        $s = $shell.CreateShortcut($lnk)
        $s.TargetPath = $pythonw
        $s.Arguments = "`"$main`""
        $s.WorkingDirectory = Join-Path $Dest 'app'
        $s.IconLocation = Join-Path $Dest 'app\ui\icon.ico'
        $s.Description = 'Everyone their own headphones while watching'
        $s.Save()
    }

    $ver = (Select-String -Path (Join-Path $Dest 'app\version.py') -Pattern 'VERSION = "(.+)"').Matches[0].Groups[1].Value
    Say "Installed version $ver. Shortcuts are on your Desktop and in the Start menu."

    # 6. Start it
    Start-Process -FilePath $pythonw -ArgumentList "`"$main`"" -WorkingDirectory (Join-Path $Dest 'app')
    Finish 0
} catch {
    Write-Host ''
    Write-Host "  Something went wrong: $($_.Exception.Message)" -ForegroundColor Yellow
    Finish 1
}
