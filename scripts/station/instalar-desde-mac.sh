#!/usr/bin/env bash
# Installs scripts/station/run-worker.ps1 on the station over SSH (run on the Mac).
# Usage: bash scripts/station/instalar-desde-mac.sh [--quitar-overrides]
set -u
AQUI="$(cd "$(dirname "$0")" && pwd)"
ORIGEN="$AQUI/run-worker.ps1"
EST="carlo@100.105.8.96"
OPTS=(-i "$HOME/.ssh/segal_estacion" -o ConnectTimeout=30 -o StrictHostKeyChecking=accept-new)
QUITAR=0
for a in "$@"; do
  case "$a" in
    --quitar-overrides) QUITAR=1 ;;
    *) echo "ERROR: opcion desconocida: $a (uso: instalar-desde-mac.sh [--quitar-overrides])"; exit 2 ;;
  esac
done
[ -f "$ORIGEN" ] || { echo "ERROR: no encuentro $ORIGEN."; exit 1; }

con_reintentos() {
  local n
  for n in 1 2 3; do
    "$@" && return 0
    echo "Reintentando conexion ($n)..." >&2; sleep 10
  done
  return 1
}

if ! con_reintentos scp -q "${OPTS[@]}" "$ORIGEN" "$EST:C:/segal/run-worker.ps1.nuevo"; then
  echo "ERROR: no pude conectar con la estacion para copiar el launcher."; exit 1
fi

# Remote steps run as a PowerShell script passed base64-encoded (avoids quoting issues across ssh/cmd).
PS=$(cat <<'PSEOF'
$ErrorActionPreference = "Stop"
$dest = "C:\segal\run-worker.ps1"
$nuevo = "C:\segal\run-worker.ps1.nuevo"
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
if (Test-Path $dest) { Copy-Item $dest "$dest.bak-$stamp" -Force }
$errs = $null; $tok = $null
[System.Management.Automation.Language.Parser]::ParseFile($nuevo, [ref]$tok, [ref]$errs) | Out-Null
if ($errs -and $errs.Count -gt 0) {
  Remove-Item $nuevo -Force
  Write-Output "PARSE_FALLO"
  exit 3
}
Move-Item $nuevo $dest -Force
if (__QUITAR__) {
  $envf = "C:\segal\station-env.ps1"
  Copy-Item $envf "$envf.bak-$stamp" -Force
  $lines = Get-Content $envf | Where-Object { $_ -notmatch "PUBLICO_MAX_ACCIONES_HORA" -and $_ -notmatch "PUBLICO_FECHA_MAX_DETALLES" }
  Set-Content -Path $envf -Value $lines -Encoding utf8
}
Stop-ScheduledTask -TaskName "Segal-Worker" -ErrorAction SilentlyContinue
Start-ScheduledTask -TaskName "Segal-Worker"
Write-Output "OK"
PSEOF
)
if [ "$QUITAR" = 1 ]; then PS="${PS//__QUITAR__/\$true}"; else PS="${PS//__QUITAR__/\$false}"; fi
B64=$(printf '%s' "$PS" | iconv -f UTF-8 -t UTF-16LE | base64 | tr -d '\n')

SALIDA=""; RC=1
for n in 1 2 3; do
  if SALIDA=$(ssh "${OPTS[@]}" "$EST" "powershell -NoProfile -ExecutionPolicy Bypass -EncodedCommand $B64" 2>&1); then
    RC=0; break
  else
    RC=$?
    [ "$RC" = 3 ] && break   # parse failure on the station is deterministic: do not retry
    echo "Reintentando conexion ($n)..." >&2; sleep 10
  fi
done
if [ "$RC" = 3 ] || printf '%s' "$SALIDA" | grep -q PARSE_FALLO; then
  echo "ERROR: el launcher nuevo no pasa el chequeo de sintaxis en la estacion; se mantiene el anterior."; exit 1
fi
if [ "$RC" != 0 ] || ! printf '%s' "$SALIDA" | grep -q '^OK'; then
  echo "ERROR: no pude instalar el launcher en la estacion (salida: $SALIDA)."; exit 1
fi
echo "LISTO: launcher instalado y estacion reiniciada."
