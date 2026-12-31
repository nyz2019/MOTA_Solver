<#
.SYNOPSIS
    Zero-injection read-only live overlay launcher for Chronicle of Scarlet.
.DESCRIPTION
    Starts `scarlet.desktop_overlay` locally using `MOTA_SCARLET_SAVE_PASS`
    (or prompts securely if unset; no secret is ever stored on disk).
    Automatically detects standard Godot 4 app_userdata save folders when
    -UserData is omitted.
.EXAMPLE
    .\scripts\launch_scarlet_overlay.ps1
.EXAMPLE
    .\scripts\launch_scarlet_overlay.ps1 -UserData "C:\Users\You\AppData\Roaming\Godot\app_userdata\ChronicleOfScarlet" -Mode web
#>
param(
    [string]$UserData = "",
    [ValidateSet("tk", "web")]
    [string]$Mode = "tk",
    [ValidateSet("right", "left")]
    [string]$Side = "right",
    [int]$Port = 8766,
    [int]$Width = 440
)

$ErrorActionPreference = "Stop"

if (-not $env:MOTA_SCARLET_SAVE_PASS) {
    $sec = Read-Host -Prompt "Enter local Scarlet save passphrase (kept in memory only)" -AsSecureString
    $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
    try {
        $env:MOTA_SCARLET_SAVE_PASS = [System.Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
    } finally {
        [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}

$argsList = @("-m", "scarlet.desktop_overlay", "--mode", $Mode, "--side", $Side, "--port", "$Port", "--width", "$Width")
if ($UserData -ne "") {
    $argsList += @("--userdata", $UserData)
}

Write-Host "[Scarlet Overlay] Launching read-only solver ($Mode mode, port $Port)..." -ForegroundColor Cyan
python @argsList
