# Stops whatever Kinestrand Relay server is listening on Port (default 8765) and starts one from this folder.
param([int]$Port = 8765)
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
function Get-HubId { Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
    Select-Object -ExpandProperty OwningProcess -Unique }

$old = @(Get-HubId)
foreach ($id in $old) {
    $name = (Get-Process -Id $id).ProcessName
    if ($name -notlike 'python*') { throw "Port $Port is held by $name (process $id). Nothing was stopped." }
}
$stateDir = if ($env:KINESTRAND_RELAY_STATE_DIR) { $env:KINESTRAND_RELAY_STATE_DIR } elseif ($env:AGENT_CHAT_STATE_DIR) { $env:AGENT_CHAT_STATE_DIR } else { Join-Path $here 'hook_state' }
New-Item -ItemType Directory -Force $stateDir | Out-Null
Set-Content (Join-Path $stateDir 'hub-start.lock') ''
foreach ($id in $old) {
    Stop-Process -Id $id -Force
    Wait-Process -Id $id -Timeout 10 -ErrorAction SilentlyContinue
}
if (@(Get-HubId).Count) { throw "A Kinestrand Relay server is still listening on $Port. Nothing new was started." }

# Python: KINESTRAND_RELAY_PYTHON / AGENT_CHAT_PYTHON, else "python" in local-config.json, else PATH.
$cfgFile = Join-Path $here 'local-config.json'
$cfg = if (Test-Path $cfgFile) { Get-Content $cfgFile -Raw | ConvertFrom-Json } else { $null }
$python = if ($env:KINESTRAND_RELAY_PYTHON) { $env:KINESTRAND_RELAY_PYTHON } elseif ($env:AGENT_CHAT_PYTHON) { $env:AGENT_CHAT_PYTHON } elseif ($cfg -and $cfg.python) { $cfg.python } else { (Get-Command python -ErrorAction Stop).Source }
Start-Process $python -ArgumentList 'server.py', '--port', $Port -WorkingDirectory $here -WindowStyle Hidden
$now = @()
foreach ($try in 1..40) {
    Start-Sleep -Milliseconds 250
    $now = @(Get-HubId)
    if ($now.Count) { break }
}
Remove-Item (Join-Path $stateDir 'hub-start.lock') -ErrorAction SilentlyContinue  # hooks may start the hub again
if ($now.Count -ne 1) { throw "Expected one Kinestrand Relay server on $Port, found $($now.Count)." }
"Kinestrand Relay restarted: process $($now[0]). Press F5 on the chat page."
