# wsl — Windows boot hook for offline session DB pruning

This directory ships a sanitized Windows Startup launcher template that invokes the WSL wrapper [`../ops-scripts/win_boot_prune_session_db.sh`](../ops-scripts/win_boot_prune_session_db.sh) at user logon. In a normal local setup the Windows Startup / HKCU Run entry does not start Orca Desktop automatically, and the WSL `@reboot` daemon ensure script does not start `orcad`. That leaves a natural offline window before Orca Desktop is opened manually; the wrapper still fails closed if any gate is not satisfied.

## Files

| File | Purpose |
| --- | --- |
| `start-session-db-prune.vbs.example` | Sanitized template for a hidden, non-blocking `WScript.Shell.Run` launcher (`0, False`) using `wsl.exe -u <WSL_USER> -- /path/to/win_boot_prune_session_db.sh` |
| `README.md` | Deployment steps, placeholders, gate behavior and safety notes |

The wrapper script itself lives only at [`../ops-scripts/win_boot_prune_session_db.sh`](../ops-scripts/win_boot_prune_session_db.sh). Deploy that single file to the WSL scripts directory; do not maintain a second copy of the logic in the Windows Startup folder.

## What the wrapper does

1. Takes a non-blocking `flock` (`~/.orca/state/win-boot-prune.lock`); a concurrent run logs `locked` and exits `0`.
2. Checks the gates below; **any gate failure appends the reason to `~/.orca/state/win-boot-prune.log` and exits `0`**. It never kills or restarts Orca processes.
   - DB exists and is at least `2 GiB` (`ORCA_PRUNE_MIN_BYTES` overrides the threshold for tests only).
   - Chat snapshot exists and its mtime is `<= 48h`; the offline core validates the JSON/contract (`{"ok":true,"result":{"bots":[...],"chats":[...]}}`) before any backup or database write.
   - `pgrep` confirms no `orcad|orcad-server\.js|daemon-entry\.js|journal-sql-(worker|reader)-entry\.js` process is alive. A failed/unavailable process probe is treated as unsafe, never as free.
   - Free disk space on both the backup filesystem and the DB filesystem is at least `max(1.5 * db_size, 3 GiB)`, hard-checked by the offline core before creating a backup (not bypassable).
3. Default mode is **live**: it first calls the existing `offline_prune_session_db.py` core with `--dry-run --days 3 --bot-chats-json ... --json --state-dir "$ORCA_ROOT"`, validates the complete JSON analysis, and only when candidates are present calls `--execute --confirm-orcad-stopped --days 3 --bot-chats-json ... --backup-dir ~/.orca/backups/session-db-<TS> --json --state-dir "$ORCA_ROOT"` (in production `ORCA_ROOT` defaults to `~/.orca`, the core's own default). Zero candidates is an explicit no-op (no database write, no new backup, existing backups untouched). At startup the wrapper appends existing user Node directories (`~/.local/bin`, `~/.local/lib/node/bin`) to the end of `PATH`, preserving the caller's explicit `PATH` order so non-login WSL startup finds user-level Node.
4. `--dry-run` calls the same core with its real `--dry-run` contract (`--days 3 --bot-chats-json ... --json --state-dir "$ORCA_ROOT"`, never combined with `--execute`): no database writes, no cold backup and no backup cleanup.
5. Only when execute exits `0` **and** the JSON result has `execute.integrityCheckAfterVacuum == "ok"` does it prune old `~/.orca/backups/session-db-*` cold backups. It keeps the latest 2 and never deletes the backup created by the current run. Analysis failures, zero candidates, rejected results and dry-runs leave every backup untouched.

The chat snapshot is exported by the regular 30-minute `cron_cleanup_chats.py --live` run (atomically, live-only, keeping the previous snapshot if collection fails or data is incomplete), so no second scheduler is needed for the boot hook.

## Deploy

1. Copy the single wrapper script into the WSL scripts directory (for example `~/.orca/bots/<utility-bot>/scripts/win_boot_prune_session_db.sh`), next to the existing `offline_prune_session_db.py`, and make it executable:

   ```bash
   chmod +x ~/.orca/bots/<utility-bot>/scripts/win_boot_prune_session_db.sh
   ```

2. Confirm the 30-minute cleanup cron is running with `--live` so `~/.orca/state/bot-chats-snapshot.json` is refreshed while Orca is running.

3. Copy `start-session-db-prune.vbs.example` to a local working copy, then replace the placeholders:

   - `<WSL_USER>` → your WSL username (for `wsl.exe -u`).
   - `/path/to/win_boot_prune_session_db.sh` → the absolute WSL path of the wrapper script from step 1.

   Keep the template free of real usernames and machine paths in this repository; put real values only in your local copy.

4. Open the current user's Windows Startup folder by pressing `Win + R`, typing `shell:startup`, and pressing Enter. That folder is `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\`. Place the filled-in copy there as `start-session-db-prune.vbs` (or create a shortcut named like `Startup.lnk` whose target is `wscript.exe "<Startup folder>\start-session-db-prune.vbs"`, matching the existing hidden VBS launcher style). The script uses window style `0` and wait `False`, so Windows does not wait for it and no console window is shown.

5. Smoke-check in WSL without touching the database:

   ```bash
   bash ~/.orca/bots/<utility-bot>/scripts/win_boot_prune_session_db.sh --dry-run
   tail -n 20 ~/.orca/state/win-boot-prune.log
   ```

   On a running Orca host the wrapper will normally log a gate skip such as `snapshot_missing`, `orcad_running` or `snapshot_gate_failed` and exit `0`; that is expected fail-closed behavior.

## Notes

- No repository file here edits the real Windows Startup directory, HKCU Run, crontab, production scripts or production databases.
- `ORCA_PRUNE_MIN_BYTES` exists only to compress thresholds in temporary isolated tests; do not set it in production.
- All wrapper environment defaults are derived from `$HOME`/`ORCA_ROOT`; no personal username or absolute home path is hardcoded.
