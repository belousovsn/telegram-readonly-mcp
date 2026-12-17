# Installs tg-readonly-mcp and opens the setup wizard. Windows PowerShell 5.1 or later.
$ErrorActionPreference = "Stop"
$source = if ($env:TG_READONLY_MCP_SOURCE) { $env:TG_READONLY_MCP_SOURCE } else {
    "https://github.com/belousovsn/telegram-readonly-mcp/archive/refs/heads/main.zip"
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "Installing uv, the tool that brings Python and the dependencies..."
    powershell -ExecutionPolicy ByPass -NoProfile -c "irm https://astral.sh/uv/install.ps1 | iex"
    $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
}

Write-Host "Installing tg-readonly-mcp..."
uv tool install --force --python 3.12 $source
if ($LASTEXITCODE -ne 0) { throw "Installation failed" }
# So that `tg-readonly-mcp` works in new terminal windows. uv reports to stderr, which
# Windows PowerShell 5.1 treats as an error under "Stop", hence the switch.
$ErrorActionPreference = "Continue"
uv tool update-shell *> $null
$ErrorActionPreference = "Stop"

$bin = (uv tool dir --bin).Trim()
& (Join-Path $bin "tg-readonly-mcp.exe") setup
