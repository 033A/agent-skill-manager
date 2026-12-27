param(
    [string]$BinDir = (Join-Path $env:LOCALAPPDATA "agent-skill-manager\bin"),
    [switch]$NoShortcut,
    [switch]$Help
)

$ErrorActionPreference = "Stop"

if ($Help) {
    Write-Host @"
Usage: .\install.ps1 [OPTIONS]

Options:
  -BinDir <DIR>    Target directory for asm.cmd / agy-manager.cmd shims
                   (default: $env:LOCALAPPDATA\agent-skill-manager\bin)
  -NoShortcut      Skip creating a Start Menu shortcut
  -Help            Show this help
"@
    exit 0
}

$RepoDir = (Resolve-Path $PSScriptRoot).Path
$LauncherCmd = Join-Path $RepoDir "bin\asm.cmd"

if (-not (Test-Path $LauncherCmd)) {
    throw "Could not find launcher at $LauncherCmd"
}

# Require Python 3.11+ (stdlib tomllib)
$PythonCmd = $null
$PythonArgs = @()
if (Get-Command py -ErrorAction SilentlyContinue) {
    $PythonCmd = "py"
    $PythonArgs = @("-3")
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $PythonCmd = "python"
} elseif (Get-Command python3 -ErrorAction SilentlyContinue) {
    $PythonCmd = "python3"
} else {
    throw "Python 3.11+ is required. Install Python from https://www.python.org/downloads/windows/"
}

& $PythonCmd @PythonArgs -c "import sys, tomllib; assert sys.version_info >= (3, 11)" | Out-Null
if ($LASTEXITCODE -ne 0) {
    $ver = (& $PythonCmd @PythonArgs --version 2>&1)
    throw "Python 3.11+ (with stdlib tomllib) is required. Found: $ver"
}

New-Item -ItemType Directory -Path $BinDir -Force | Out-Null

$ShimContent = "@echo off`r`ncall `"$LauncherCmd`" %*`r`n"
$AsmShim = Join-Path $BinDir "asm.cmd"
$AgyShim = Join-Path $BinDir "agy-manager.cmd"
Set-Content -Path $AsmShim -Value $ShimContent -Encoding ASCII -NoNewline
Set-Content -Path $AgyShim -Value $ShimContent -Encoding ASCII -NoNewline

Write-Host "Installed CLI launchers:"
Write-Host "  $AsmShim -> $LauncherCmd"
Write-Host "  $AgyShim -> $LauncherCmd"

# Add $BinDir to User PATH idempotently
$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
$PathEntries = @()
if ($UserPath) {
    $PathEntries = $UserPath -split ";" | Where-Object { $_.Trim() -ne "" }
}
$NormalizedBin = $BinDir.TrimEnd("\")
$AlreadyOnPath = $PathEntries | Where-Object { $_.TrimEnd("\") -ieq $NormalizedBin }
if (-not $AlreadyOnPath) {
    $NewUserPath = (@($PathEntries) + $BinDir) -join ";"
    [Environment]::SetEnvironmentVariable("Path", $NewUserPath, "User")
    $env:Path = "$BinDir;$env:Path"
    Write-Host "Added $BinDir to your User PATH. Restart open terminals to pick it up."
} else {
    Write-Host "$BinDir is already on your User PATH."
}

if (-not $NoShortcut) {
    $StartMenuDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
    if (Test-Path $StartMenuDir) {
        $ShortcutPath = Join-Path $StartMenuDir "Agent Skill Manager.lnk"
        $WshShell = New-Object -ComObject WScript.Shell
        $Shortcut = $WshShell.CreateShortcut($ShortcutPath)
        $Shortcut.TargetPath = $AsmShim
        $Shortcut.WorkingDirectory = $RepoDir
        $Shortcut.Description = "Manage skills, plugins, and MCP servers for Antigravity, Codex, and Claude Code"
        $Shortcut.WindowStyle = 7  # Minimized console window
        $Shortcut.Save()
        Write-Host "Created Start Menu shortcut: $ShortcutPath"
    }
}

Write-Host ""
Write-Host "Done. Run 'asm' (or 'agy-manager') to launch."
