<#
.SYNOPSIS
    Manage Ellie Start Menu shortcut, taskbar-pinnable shortcut, and optional Windows autostart.
    Never creates any Desktop shortcut.
#>
param(
    [switch]$InstallStartMenu,
    [switch]$EnableAutostart,
    [switch]$DisableAutostart,
    [switch]$Status
)

$ErrorActionPreference = "Stop"

$ProjectDir = Split-Path -Parent $PSScriptRoot
$PythonW = Join-Path $ProjectDir ".venv\Scripts\pythonw.exe"
$ScriptPath = Join-Path $ProjectDir "ellie.py"
$IconPath = Join-Path $ProjectDir "assets\ellie.ico"

$StartMenuDir = [Environment]::GetFolderPath("Programs")
$StartMenuLink = Join-Path $StartMenuDir "Ellie.lnk"
$ProjectLink = Join-Path $ProjectDir "Ellie.lnk"

$StartupDir = [Environment]::GetFolderPath("Startup")
$AutostartLink = Join-Path $StartupDir "Ellie.lnk"

function New-EllieShortcut {
    param(
        [string]$LinkPath,
        [string]$ExtraArgs = "",
        [string]$Description = "Ellie AI Companion"
    )
    if (-not (Test-Path $PythonW)) {
        throw "Could not find pythonw.exe at $PythonW"
    }
    $shell = New-Object -ComObject WScript.Shell
    $sc = $shell.CreateShortcut($LinkPath)
    $sc.TargetPath = $PythonW
    if ([string]::IsNullOrWhiteSpace($ExtraArgs)) {
        $sc.Arguments = "`"$ScriptPath`""
    } else {
        $sc.Arguments = "`"$ScriptPath`" $ExtraArgs"
    }
    $sc.WorkingDirectory = $ProjectDir
    $sc.WindowStyle = 7  # Minimized / no console window
    $sc.Description = $Description
    if (Test-Path $IconPath) {
        $sc.IconLocation = "$IconPath,0"
    }
    $sc.Save()
}

if ($InstallStartMenu) {
    New-EllieShortcut -LinkPath $StartMenuLink -Description "Ellie AI Companion (Ctrl+Alt+E to toggle)"
    Write-Output "Start Menu shortcut created: $StartMenuLink"
    New-EllieShortcut -LinkPath $ProjectLink -Description "Ellie AI Companion (Right-click -> Pin to taskbar)"
    Write-Output "Taskbar-pinnable shortcut created: $ProjectLink"
}

if ($EnableAutostart) {
    New-EllieShortcut -LinkPath $AutostartLink -ExtraArgs "--hidden" -Description "Ellie AI Companion (Autostart hidden)"
    Write-Output "Autostart enabled: $AutostartLink"
}

if ($DisableAutostart) {
    if (Test-Path $AutostartLink) {
        Remove-Item -Path $AutostartLink -Force
        Write-Output "Autostart disabled (removed): $AutostartLink"
    } else {
        Write-Output "Autostart was already disabled."
    }
}

if ($Status -or (-not $InstallStartMenu -and -not $EnableAutostart -and -not $DisableAutostart)) {
    Write-Output "Start Menu shortcut : $(if (Test-Path $StartMenuLink) { $StartMenuLink } else { 'missing' })"
    Write-Output "Pinnable shortcut   : $(if (Test-Path $ProjectLink) { $ProjectLink } else { 'missing' })"
    Write-Output "Autostart entry     : $(if (Test-Path $AutostartLink) { $AutostartLink } else { 'disabled' })"
    $desktopLink = Join-Path ([Environment]::GetFolderPath("Desktop")) "Ellie.lnk"
    Write-Output "Desktop shortcut    : $(if (Test-Path $desktopLink) { 'PRESENT' } else { 'none (clean)' })"
}
