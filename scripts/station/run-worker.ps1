# The sync worker on the station, as a foreground process for the Task Scheduler.
#
# 1. Kill switch: it only runs while C:\segal\worker.enabled exists.
# 2. It updates itself from main (fast-forward only, never over local changes).
# 3. IP guard: before starting it checks that the PJUD accepts a login from THIS network
#    (one POST to sessionN.php: 200/302 = accepted; the F5 rejection page = blocked). While it does not,
#    it waits (5, 10 ... 30 min) and tells the operator once on Telegram instead of hammering.
$ErrorActionPreference = "Continue"
$logDir = "C:\segal\logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$log = "$logDir\worker.log"
function Log($m) { ("{0:yyyy-MM-dd HH:mm:ss} run-worker: {1}" -f (Get-Date), $m) | Add-Content -Path $log -Encoding utf8 }

if (-not (Test-Path C:\segal\worker.enabled)) { Log "worker.enabled missing: not starting (by design)"; exit 0 }
if ((Test-Path $log) -and ((Get-Item $log).Length -gt 100MB)) { Move-Item $log "$log.old" -Force }

. C:\segal\station-env.ps1
if (-not $root) { $root = "C:\segal\segal-case-tracker" }

# Never log the exception text of a Telegram call: its URL carries the bot token.
function Notify($text) {
  if (-not ($env:TELEGRAM_BOT_TOKEN -and $env:TELEGRAM_CHAT_ID)) { return }
  try {
    Invoke-RestMethod -Uri ("https://api.telegram.org/bot" + $env:TELEGRAM_BOT_TOKEN + "/sendMessage") -Method Post `
      -Body @{ chat_id = $env:TELEGRAM_CHAT_ID; text = "[Estacion Segal] " + $text } -TimeoutSec 15 | Out-Null
  } catch { Log ("telegram not sent: " + $_.Exception.GetType().Name) }
}
function Egress-Ip { try { (Invoke-RestMethod -Uri "https://api.ipify.org" -TimeoutSec 10).ToString().Trim() } catch { "desconocida" } }
# Returns @{ Code = <http status or 0>; Blocked = <bool> }. Same call that works today: POST sessionN.php,
# no custom headers, 60 s. Blocked = the F5 rejection page came back (any status).
function Test-PjudLogin {
  $code = 0
  $body = ""
  try {
    $r = Invoke-WebRequest -Uri "https://oficinajudicialvirtual.pjud.cl/sessionN.php" -Method Post -MaximumRedirection 0 `
      -UseBasicParsing -TimeoutSec 60
    $code = [int]$r.StatusCode
    $body = [string]$r.Content
  } catch {
    if ($_.Exception.Response) {
      $code = [int]$_.Exception.Response.StatusCode
      try {
        $sr = New-Object System.IO.StreamReader($_.Exception.Response.GetResponseStream())
        $body = $sr.ReadToEnd()
        $sr.Close()
      } catch { }
    }
    if ((-not $body) -and $_.ErrorDetails -and $_.ErrorDetails.Message) { $body = [string]$_.ErrorDetails.Message }
  }
  $blocked = $false
  if ($body -and $body.Contains("La URL solicitada ha sido rechazada")) { $blocked = $true }
  return @{ Code = $code; Blocked = $blocked }
}

# --- 2. self-update (never fatal) ---------------------------------------------------------------
try {
  $env:GIT_SSH_COMMAND = "ssh -i C:/Users/carlo/.ssh/id_ed25519 -o IdentitiesOnly=yes -o UserKnownHostsFile=C:/Users/carlo/.ssh/known_hosts -o StrictHostKeyChecking=yes -o BatchMode=yes"
  $g = @("-c", "safe.directory=C:/segal/segal-case-tracker", "-C", $root)
  $branch = (& git @g rev-parse --abbrev-ref HEAD 2>$null)
  $dirty = (& git @g status --porcelain 2>$null | Measure-Object).Count
  if ($branch -eq "main" -and $dirty -eq 0) {
    $lockBefore = (& git @g rev-parse "HEAD:poetry.lock" 2>$null)
    $before = (& git @g rev-parse --short HEAD 2>$null)
    & git @g pull --ff-only --quiet 2>&1 | Out-Null
    $after = (& git @g rev-parse --short HEAD 2>$null)
    $lockAfter = (& git @g rev-parse "HEAD:poetry.lock" 2>$null)
    Log "update: $before -> $after"
    if ($lockBefore -ne $lockAfter) { Log "poetry.lock changed: dependencies need an update"; Notify "Cambio poetry.lock en main: hay que actualizar las dependencias de la estacion (el worker sigue con las actuales)." }
  } else { Log "update skipped (branch '$branch', local changes: $dirty)" }
} catch { Log ("update failed (non-fatal): " + $_.Exception.GetType().Name) }

# --- 2b. launcher self-propagation (never fatal) -------------------------------------------------
# The repo copy is the source of truth. If it differs from the running launcher and parses cleanly,
# install it (keeping the previous one as .prev) and re-launch so the new version runs.
try {
  $self = "C:\segal\run-worker.ps1"
  $repoCopy = "$root\scripts\station\run-worker.ps1"
  if ((Test-Path $repoCopy) -and ((Get-FileHash $repoCopy).Hash -ne (Get-FileHash $self).Hash)) {
    $parseErrors = $null
    $tokens = $null
    [System.Management.Automation.Language.Parser]::ParseFile($repoCopy, [ref]$tokens, [ref]$parseErrors) | Out-Null
    if ($parseErrors -and $parseErrors.Count -gt 0) {
      Log ("launcher in repo has parse errors (" + $parseErrors.Count + "); keeping the current one")
    } else {
      Copy-Item $self "$self.prev" -Force
      Copy-Item $repoCopy $self -Force
      Log "launcher updated from repo"
      & powershell -NoProfile -ExecutionPolicy Bypass -File C:\segal\run-worker.ps1
      exit $LASTEXITCODE
    }
  }
} catch { Log ("launcher update failed (non-fatal): " + $_.Exception.GetType().Name) }

# --- 3. IP guard --------------------------------------------------------------------------------
$delay = 300
$waited = $false
$blockNotified = $false
while ($true) {
  if (-not (Test-Path C:\segal\worker.enabled)) { Log "kill switch removed while waiting"; exit 0 }
  $res = Test-PjudLogin
  $code = $res.Code
  if ($res.Blocked) {
    Log "PJUD rejected this network (blocked); waiting $delay s"
    if (-not $blockNotified) {
      $blockNotified = $true
      $waited = $true
      Notify ("El worker NO arranco: el PJUD rechazo esta red (bloqueada). IP de salida: " + (Egress-Ip) + ". Reintenta cada 5 a 30 minutos y avisa cuando arranque.")
    }
  } elseif ($code -eq 200 -or $code -eq 302) {
    break
  } else {
    Log "PJUD login check: HTTP $code (not accepted); waiting $delay s"
    if (-not $waited) {
      $waited = $true
      Notify ("El worker NO arranco: el PJUD no acepta el login desde esta red (respuesta " + $code + "). IP de salida: " + (Egress-Ip) + ". Reintenta cada 5 a 30 minutos y avisa cuando arranque.")
    }
  }
  Start-Sleep -Seconds $delay
  $delay = [Math]::Min($delay + 300, 1800)
}
$ip = Egress-Ip
Log "PJUD login check OK (HTTP $code) from $ip"
if ($waited) { Notify ("El PJUD volvio a aceptar el login (IP " + $ip + "): " + $(if (Test-Path C:\segal\dryrun) { "modo prueba, el worker NO arranca." } else { "el worker arranca." })) } else { Notify ("Worker iniciado (IP " + $ip + ", version " + (& git -c safe.directory=C:/segal/segal-case-tracker -C $root rev-parse --short HEAD) + ").") }

# --- wait for the local Cloud SQL proxy and Redis ----------------------------------------------
foreach ($port in 5433, 6379) {
  $ok = $false
  for ($i = 0; $i -lt 30; $i++) {
    if ((Test-NetConnection -ComputerName 127.0.0.1 -Port $port -WarningAction SilentlyContinue).TcpTestSucceeded) { $ok = $true; break }
    Start-Sleep -Seconds 2
  }
  if (-not $ok) { Log "port $port not listening after 60 s; continuing, the worker will retry" }
}

if (Test-Path C:\segal\dryrun) { Log "dry run: every check passed, stopping before the worker (delete C:\segal\dryrun to run for real)"; exit 0 }

Set-Location $root
Log "starting worker"
& "$root\.venv\Scripts\python.exe" -m app.workers.sync_scheduler *>> $log
$code = $LASTEXITCODE
Log "worker exited with code $code"
if ($code -eq 3) {
  # Remote restart requested (S7): start this launcher again right here, so the restart never
  # depends on the Task Scheduler's restart settings, and it also pulls the latest code.
  Log "remote restart requested: relaunching (with self-update)"
  & powershell -NoProfile -ExecutionPolicy Bypass -File C:\segal\run-worker.ps1
  exit $LASTEXITCODE
}
if ($code -ne 0) { Notify ("El worker termino con error (codigo " + $code + "); Windows lo reinicia en 1 minuto.") }
exit $code
