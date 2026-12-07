# Station scripts

## `run-worker.ps1`

The station launcher, run by the `Segal-Worker` scheduled task as `C:\segal\run-worker.ps1`.

- Kill switch: only runs while `C:\segal\worker.enabled` exists.
- Loads `C:\segal\station-env.ps1`, rotates the log, and fast-forwards the repo (`git pull --ff-only`, only on a clean `main`).
- Self-propagation: if this repo copy differs from the running launcher and parses cleanly, it replaces `C:\segal\run-worker.ps1` (previous kept as `.prev`) and relaunches.
- Startup check: POST to `sessionN.php` (60 s, 200 or 302 = OK). If PJUD answers with the rejection page ("La URL solicitada ha sido rechazada") it logs it, alerts once on Telegram and keeps waiting (5 to 30 min) instead of starting.
- Then waits for the Cloud SQL proxy and Redis and starts the worker.

## `instalar-desde-mac.sh`

Run on the Mac. Copies `run-worker.ps1` to the station over SSH, keeps a timestamped backup of the old one (`run-worker.ps1.bak-<timestamp>`), parse-checks the new one on the station (the old one stays if it fails) and restarts the `Segal-Worker` task.

```bash
bash scripts/station/instalar-desde-mac.sh
```

`--quitar-overrides` also removes the `PUBLICO_MAX_ACCIONES_HORA` and `PUBLICO_FECHA_MAX_DETALLES` lines from `C:\segal\station-env.ps1` (backup first).
