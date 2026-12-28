# Operations

How to install, run, back up, and troubleshoot Video Dehydrator 2 on macOS and Linux.

## Services

Three `launchd` daemons, all running as your normal user (not root):

| Label | Command | Lifetime |
| --- | --- | --- |
| `com.example.vd-web` | `vd-web --config <project>/config.toml` | Always on (`RunAtLoad`, `KeepAlive`). |
| `com.example.vd-scan` | `vd-scan --config <project>/config.toml` | Runs on a schedule (`StartCalendarInterval`, daily at 03:00 in the template) and exits. |
| `com.example.vd-encode` | `vd-encode --config <project>/config.toml --daemon` | Always on (`RunAtLoad`, `KeepAlive`). |

Templates are in [`launchd/`](../launchd/). Replace `<USER>` with your macOS user name and adjust paths if the project is not in `/Users/<USER>/vd`.

Each template launches the program through `/bin/zsh -c "..."`. This wrapper matches the setup used during development, where it was needed for the service to inherit the permissions described below. Keep it unless you have verified that direct execution works on your system.

### Install

```bash
cd /Users/<USER>/vd
for s in web scan encode; do
  sed "s/&lt;USER&gt;/$(whoami)/g" launchd/com.example.vd-$s.plist.example > /tmp/com.example.vd-$s.plist
  plutil -lint /tmp/com.example.vd-$s.plist
  sudo cp /tmp/com.example.vd-$s.plist /Library/LaunchDaemons/
  sudo chown root:wheel /Library/LaunchDaemons/com.example.vd-$s.plist
  sudo chmod 644 /Library/LaunchDaemons/com.example.vd-$s.plist
  sudo launchctl bootstrap system /Library/LaunchDaemons/com.example.vd-$s.plist
done
```

If a daemon with the same label is already loaded, unload it first with `sudo launchctl bootout system/com.example.vd-<name>`.

### Manage

```bash
# Status
sudo launchctl print system/com.example.vd-encode | head -20
ps -axo pid,ppid,etime,command | grep '[v]d-'

# Restart after changing code or worker-pool sizes
sudo launchctl kickstart -k system/com.example.vd-encode
sudo launchctl kickstart -k system/com.example.vd-web

# Run a scan now (or use Scan Now in the UI)
sudo launchctl kickstart system/com.example.vd-scan

# Stop and unload
sudo launchctl bootout system/com.example.vd-encode
```

To pause encoding without unloading the daemon, use **Stop Worker** in the UI. That creates `work/worker-paused`, which survives restarts; **Start Worker** on the Encoding tab, or **Start Encode** in the header, removes it. **Finish & Stop** creates `work/worker-draining` instead: active encodes finish (including checks, VMAF, and swap), no new jobs are claimed, and the daemon then pauses. While the worker is finishing you can **Keep Running** to resume claiming, or **Stop Worker** to stop immediately. Header **Start Encode** stays disabled during that finish-and-stop wait.

As an alternative without `sudo`, the same plists can be installed as LaunchAgents in `~/Library/LaunchAgents/` (remove the `UserName` key) and loaded with `launchctl bootstrap gui/$(id -u) ...`. LaunchAgents run only while that user is logged in.

## Linux services (systemd)

Templates are in [`systemd/`](../systemd/). `scripts/install.sh` renders them for you.

| Unit | Purpose |
| --- | --- |
| `vd-web.service` | Dashboard, always on. |
| `vd-encode.service` | Encode daemon, always on. |
| `vd-scan.service` | One-shot scan. |
| `vd-scan.timer` | Starts `vd-scan.service` daily (`OnCalendar`). |

Per-user units live in `~/.config/systemd/user/` (omit `User=` and use `WantedBy=default.target`):

```bash
systemctl --user daemon-reload
systemctl --user enable --now vd-web vd-encode vd-scan.timer
systemctl --user status vd-encode
systemctl --user restart vd-encode vd-web
systemctl --user start vd-scan.service
loginctl show-user "$USER" --property=Linger   # sudo loginctl enable-linger "$USER" to run without a login
```

System units live in `/etc/systemd/system/` with `User=<your user>` and use the same commands with `sudo systemctl`.

## Full Disk Access

macOS privacy protection (TCC) can block background services from reading network volumes or protected folders. If scans see empty folders or "Operation not permitted" errors:

1. Open **System Settings → Privacy & Security → Full Disk Access**.
2. Add the programs the daemons run: `/bin/zsh` and the Python interpreter used in the plist (for Homebrew, the real `Python.app` binary inside the Cellar, which you can find with `ps` while a service is running).
3. Restart the daemons.

## NAS and NFS permissions

- Scanning only needs read access to the media roots.
- Swapping needs write access to the folder that contains the file, because the original is moved into `<folder>/.vd-originals/` and the new file is written beside it.
- On NFSv3 mounts from a Synology NAS, permission mapping can be misleading: `os.access(..., W_OK)` may check the local user id against a different remote id (for example when the export maps all users to admin). Video Dehydrator therefore tests writability by creating and immediately deleting a hidden zero-byte file `.vd-write-test.<pid>.<thread>` in the folder. It never touches media files.
- The result is cached in `files.dir_writable` and `files.dir_perm_info` (owner uid/gid and mode). Auto-queue skips folders that are not writable, and auto-approve falls back to manual review when a folder is read-only.
- If a swap fails with a permissions error, fix the folder permissions on the NAS and retry **Approve**. The staged encode is kept while the job waits for review.
- Keep `vd.db` and the staging directory on the host's local disk. SQLite WAL over NFS is not supported.

## Files and logs

| Path | Purpose |
| --- | --- |
| `config.toml` | Settings (not committed). |
| `config.toml.bak` | Previous settings, written on each save from the UI. |
| `vd.db`, `vd.db-wal`, `vd.db-shm` | Database and WAL files. Never delete the WAL/SHM files while services are running. |
| `work/` | Staging folders per job, plus `worker-paused`, `worker-draining`, and `job-cancel/`. |
| `encode.log`, `encode.err` | `vd-encode` output. |
| `scan.log`, `scan.err` | `vd-scan` output. |
| `web.log`, `web.err` | `vd-web` output. |
| `encode.lock`, `scan.lock` | Single-instance locks containing the owner pid. |
| `backups/` | Manual backups. |

## Backups

Back up before upgrades or maintenance. The SQLite backup command gives a consistent copy even while the services are running:

```bash
cd /Users/<USER>/vd
ts=$(date +%Y%m%d-%H%M%S)
mkdir -p backups
tar czf backups/vd-code-$ts.tgz bin lib config.toml
sqlite3 vd.db ".backup backups/vd-$ts.db"
```

Originals of swapped files live in `.vd-originals/` folders on the media volume, not in `backups/`.

## Maintenance and reset

Settings → **Maintenance / Reset**, and the `vd-reset` CLI, share the same reset helper. None of these touch media files.

| Action | Effect |
| --- | --- |
| Clear Stuck / Failed Jobs | Remove jobs in `running`, `encoding`, `validating`, `failed`, `failed_check`, `canceled` and their staging folders. |
| Clear Error Banners | Clear stored errors on `scan_status` and `encode_status`. |
| Reset All Jobs & Staging | Delete all jobs and clean the staging directory. Asks for confirmation. |
| Master Reset All | Reset all jobs and staging, purge soft-deleted rows, clear error banners. Asks for confirmation. |
| Purge deleted (dashboard) | Remove soft-deleted database rows. |
| Purge .vd-originals (History) | Permanently delete reclaimable backups after a dry-run listing and confirmation. Undo is no longer possible afterwards. |

`vd-reset` is a dry run unless `--yes` is given:

```bash
bin/vd-reset --stuck-jobs          # preview
bin/vd-reset --stuck-jobs --yes    # apply
bin/vd-reset --originals           # list reclaimable backups
bin/vd-reset --stamps              # list analysis stamps
bin/vd-reset --all --wipe-files    # also clear files/decisions for a fresh scan (with --yes)
```

Options: `--config`, `--db`, `--dry-run`, `--yes`, `--jobs` / `--all-jobs`, `--stuck-jobs`, `--deleted`, `--errors`, `--all`, `--wipe-files`, `--originals`, `--stamps`.

Cautions:

- The `all_jobs` and `all` scopes send `SIGTERM` to the running `vd-encode`. Under `launchd` with `KeepAlive` it is restarted. Pause the worker first if you want it to stay paused.
- Reset refuses to clean a staging directory that points at a mounted volume (`/mnt`, `/Volumes`, or `/System/Volumes/Data/mnt`).
- Cleaning the staging directory also removes `work/worker-paused` if it is there, which resumes a paused daemon.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| UI says **Daemon offline** | `sudo launchctl print system/com.example.vd-encode`; read `encode.err`. |
| Worker shows **Paused** | `work/worker-paused` exists. Click **Start Worker** or header **Start Encode**. |
| Worker shows **Finishing…** | `work/worker-draining` exists. Current jobs finish, then the worker pauses. **Keep Running** resumes claiming; **Stop Worker** stops immediately. Header **Start Encode** stays disabled until the worker is paused or running again. |
| Worker shows paused for staging cap | Free space in staging, `staging_cap_gb`, `min_free_gb`. |
| Jobs stay queued | Daemon paused, finishing, or offline; staging cap; worker slots busy. |
| Auto-queue adds nothing | Use **Preview Auto-Queue**: it shows block reasons (`disabled`, `queue_full`, `pending_review_limit`, `workspace_free_low`, `staging_cap`) and skip counts per reason. |
| Approve fails with a permissions error | Folder is read-only over NFS; fix NAS permissions and retry. |
| `database is locked` | Usually transient; writes retry with backoff. Check for long-running writers and that the DB is on local disk. |
| Scan misses a root | Root not mounted or timed out; see `scan.err` and `/api/scan/errors`. Missing-file marking is skipped for roots with errors. |
| Scan ignores configured roots | The scan daemon command line includes `--roots`, which overrides `[scan] roots`. |
| VMAF errors | ffmpeg built without `libvmaf`: `ffmpeg -hide_banner -filters | grep libvmaf`. |
| Settings change to worker counts has no effect | Restart the encode daemon. |
