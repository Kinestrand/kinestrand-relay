# Desktop launcher: starts the Kinestrand Relay hub if nothing is listening on Port, then opens the chat page.
param([int]$Port = 8765)
$up = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if (-not $up) {
    try { & (Join-Path $PSScriptRoot 'restart-hub.ps1') -Port $Port | Out-Null }
    catch {
        Add-Type -AssemblyName PresentationFramework
        [System.Windows.MessageBox]::Show("Kinestrand Relay could not start:`n$($_.Exception.Message)", 'Kinestrand Relay') | Out-Null
        exit 1
    }
}
Start-Process "http://127.0.0.1:$Port/"
