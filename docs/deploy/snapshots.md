# Snapshots for backups and sync (format 3)

A format 3 ledger keeps its data in `ledger.sqlite3` and its write-ahead log. A
backup or a folder sync that copies those files while a save runs can copy a
database caught between two states. The ledger folder also holds `.format3/`
(exports and the format 2 recovery copy), so syncing the whole folder copies
far more than the ledger itself.

Back up and sync a **snapshot** instead. The store writes it with SQLite's backup
API, which copies one committed revision even while a save runs. A snapshot is a
folder with the database, filed evidence (`Bills/`, Trash files and review
evidence), `AGENTS.md`, `readers/`, `checks/`, the format 2 recovery copy of a
converted ledger (left out of the sync snapshot) and `snapshot-manifest.json`, which lists the revision it holds and every file's hash.
The examples use placeholders such as `/path/to/AgentExpense`; replace every one.
An older JSON ledger has no snapshots: convert it first (`make upgrade-ledger ARGS="--to 3"`).

## Before a backup

```sh
make snapshot DEST=/path/to/backups/expenses KEEP=1
```

This waits for the ledger lock, so it never starts in the middle of a save. It
publishes a checked snapshot in `DEST` and prints its path. `KEEP=1` then removes
older snapshots of the same ledger from `DEST`; leave it out to keep them all.
`DEST` must be absolute. Point your backup tool at `DEST`, and leave the live
ledger folder out of the backup (or exclude `ledger.sqlite3*`, `.format3/` and
`drafts/`). Use a `DEST` of its own: the sync folder below keeps only one snapshot
and would remove the backups.

### systemd (Linux)

A user service and timer that publish a snapshot, then back it up with restic.
`make snapshot` runs `uv`, so `PATH` must include it.

`~/.config/systemd/user/expense-backup.service`:

```ini
[Unit]
Description=AgentExpense snapshot and backup

[Service]
Type=oneshot
WorkingDirectory=/path/to/AgentExpense
Environment=LEDGER_DIR=/path/to/ledger
Environment=PATH=/path/to/uv/folder:/usr/local/bin:/usr/bin:/bin
Environment=RESTIC_REPOSITORY=/path/to/restic/repository
Environment=RESTIC_PASSWORD_FILE=/path/to/restic/password
ExecStart=/usr/bin/make snapshot DEST=/path/to/backups/expenses KEEP=1
ExecStart=/usr/bin/restic backup /path/to/backups/expenses
```

`~/.config/systemd/user/expense-backup.timer`:

```ini
[Unit]
Description=Daily AgentExpense backup

[Timer]
OnCalendar=daily
Persistent=true

[Install]
WantedBy=timers.target
```

Then `systemctl --user daemon-reload && systemctl --user enable --now expense-backup.timer`.
Logs: `journalctl --user -u expense-backup.service`.

### launchd (macOS)

Save as `~/Library/LaunchAgents/org.example.agentexpense-backup.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>org.example.agentexpense-backup</string>
  <key>WorkingDirectory</key>
  <string>/path/to/AgentExpense</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string>
    <string>-c</string>
    <string>make snapshot DEST=/path/to/backups/expenses KEEP=1 &amp;&amp; restic backup /path/to/backups/expenses</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/path/to/uv/folder:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    <key>LEDGER_DIR</key>
    <string>/path/to/ledger</string>
    <key>RESTIC_REPOSITORY</key>
    <string>/path/to/restic/repository</string>
    <key>RESTIC_PASSWORD_FILE</key>
    <string>/path/to/restic/password</string>
  </dict>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key>
    <integer>3</integer>
    <key>Minute</key>
    <integer>0</integer>
  </dict>
  <key>StandardOutPath</key>
  <string>/Users/you/Library/Logs/agentexpense/backup.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/you/Library/Logs/agentexpense/backup.log</string>
</dict>
</plist>
```

Create the log folder first (`mkdir -p ~/Library/Logs/agentexpense`); launchd does
not create it. Load it with `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/org.example.agentexpense-backup.plist`
and run it once now with `launchctl kickstart gui/$(id -u)/org.example.agentexpense-backup`.

## For sync

The server can keep one snapshot in a folder that a sync tool copies to your
other computers. Add to the application's `local.json`:

```json
{"snapshots": {"folder": "/path/to/sync/expenses", "delay": 60}}
```

The parent of `folder` must exist: the server creates only `folder` itself, so a
folder on a volume that is not mounted is refused. After each save, and on its
30-second maintenance check (which also finds price updates and other changes made
outside the server), the server waits until saves have stayed quiet for `delay`
seconds (default 60). It then takes the ledger lock without waiting (when a save
holds it, it tries again after another quiet period), stages a snapshot and
releases the lock. It brings `folder/snapshot` up to that revision in place and
writes `mirrored.json`:

```json
{"revision": "<incarnation>-<change number>", "snapshot": "snapshot", "mirrored_at": "<UTC time>"}
```

`revision` is the last mirrored change. A restart does not repeat a snapshot of a
revision the folder already holds. Keep `folder` outside the ledger and apart from
any `make snapshot` `DEST`, let only this server write to it, and sync it instead of
the ledger folder. A failed snapshot is logged once per distinct error and retried
on maintenance checks after a growing wait (up to an hour).

The sync snapshot holds the database, filed evidence, `AGENTS.md`, `readers/`,
`checks/` and its manifest, but not the format 2 recovery copy: that copy never
changes after the switch, and `make snapshot` backups keep it. Files that did not
change keep their path, size and modification time, so after a save a sync tool
sends the database, the files that changed and the manifest, never the unchanged
evidence again. While the snapshot changes, `mirrored.json` and
`snapshot/snapshot-manifest.json` are absent; both return once every file matches.

Have the sync tool ignore `.agentexpense-snapshot-*`, the folders and lock where a
snapshot is staged, and `.*.format3-tmp`, the manifest's temporary file while it is
written. A sync caught mid-update copies a snapshot without a manifest or with
files that differ from it; the next sync completes it. Snapshots and `restore`
leave out Finder's `.DS_Store` files, so browsing the copy on a Mac does not stop a
restore; any other file added to the copy does. On another computer,
`mirrored.json` can arrive before the snapshot's files: it only says what was sent.
Trust a snapshot once `restore` (below) has checked every hash; it refuses one
without a manifest.

For example, with unison on a computer that only reads the snapshot:

```text
root = ssh://server//path/to/sync/expenses
root = /path/to/local/expenses
ignore = Name .agentexpense-snapshot-*
ignore = Name .*.format3-tmp
ignore = Name .DS_Store
force = ssh://server//path/to/sync/expenses
```

The server reads `local.json` when it starts. Restart it after changing the setting:
`systemctl --user restart expense-dashboard.service` with [systemd](systemd.md), or
`launchctl kickstart -k gui/$(id -u)/org.example.agentexpense` with [launchd](launchd.md).

## Restoring a snapshot

```sh
uv run --locked --project review-dashboard/server python scripts/ledger/format3_snapshot.py restore --root /path/to/snapshot --destination /path/to/new/ledger
```

For the sync snapshot, `--root` is `/path/to/sync/expenses/snapshot`. `restore`
checks every hash, writes a new ledger folder (it refuses an existing one) and
opens it with a fresh incarnation. A ledger restored from the sync snapshot has no
format 2 recovery copy, so it cannot switch back to format 2. Answering **Who made
this change?** about a change made before the switch still works there, but the
answer is recorded without the change's diff and evidence, and its audit note says
so. Restore from a `make snapshot` backup when you need those. See
[migrations/README.md](../../migrations/README.md) for the format 3 recovery copy
and switching back.
