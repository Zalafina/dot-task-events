param([ValidateRange(0,65535)][int]$CallbackProxyPort=0)
$ErrorActionPreference = 'Stop'
$python = (Get-Command python.exe -ErrorAction Stop).Source
Push-Location -LiteralPath $PSScriptRoot
try {
  $portFile = Join-Path $env:LOCALAPPDATA 'DotTaskEvents-Probe\port.txt'
  if (Test-Path -LiteralPath $portFile) {
    $existing = $null
    try {
      $raw = & $python -B dot_events.py status 2>$null
      if ($LASTEXITCODE -eq 0) { $existing = $raw | ConvertFrom-Json }
    } catch { }
    if ($null -ne $existing) {
      $expectedHost = if ($CallbackProxyPort) { '127.0.0.1' } else { $null }
      if ([int]$existing.callback_proxy_port -ne $CallbackProxyPort -or $existing.callback_proxy_host -ne $expectedHost) {
        throw 'Service is running with different callback transport settings. Stop only its verified PID before changing the mode; no process was changed.'
      }
      $raw; return
    }
  }
  $launchArgs=@('-B','dot_events.py','serve')
  if ($CallbackProxyPort) { $launchArgs+=@('--callback-proxy-port',[string]$CallbackProxyPort) }
  $p = Start-Process -FilePath $python -ArgumentList $launchArgs -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru
  $ready = $false
  for ($i=0; $i -lt 25; $i++) {
    Start-Sleep -Milliseconds 200
    if ($p.HasExited) { throw 'Local service exited; run python -B dot_events.py serve in this directory for diagnostics.' }
    if (Test-Path -LiteralPath $portFile) {
      try { $status = & $python -B dot_events.py status 2>$null; if ($LASTEXITCODE -eq 0) { $ready = $true; break } } catch { }
    }
  }
  if (-not $ready) { throw "Local service PID $($p.Id) did not signal readiness. No tunnel was changed." }
  $port = Get-Content -LiteralPath (Join-Path $env:LOCALAPPDATA 'DotTaskEvents-Probe\port.txt') -ErrorAction Stop
  "Local service PID $($p.Id); MCP http://127.0.0.1:$port/mcp . No tunnel was changed."
} finally { Pop-Location }
