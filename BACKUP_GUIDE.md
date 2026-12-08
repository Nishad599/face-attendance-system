# Backup and restore

One script makes backups: `backup_cron.sh`. (The old `backup.sh` copied the
live database with `cp`, which misses recent writes held in
`attendance.db-wal`, and pointed at a `restore.sh` that never existed. It is
gone.)

## What a backup contains

`backups/attendance-backup-<stamp>.tar.gz`, holding:

- `database/attendance.db` — a consistent online snapshot (`sqlite3 .backup`),
  checked with `PRAGMA quick_check` before it is archived
  (or `database/attendance.sql` from `pg_dump` when `DATABASE_URL` is Postgres)
- `student_photos/`
- `env.backup` (your `.env` — SMTP and database credentials), `cert.pem`, `key.pem`

The archive is `chmod 600` because it holds credentials.

## Run it

```bash
cd ~/student
./backup_cron.sh --dry-run      # show what it would do
./backup_cron.sh                # make a backup now
```

Nightly at 01:30 (crontab -e):

```
30 1 * * * cd $HOME/student && BACKUP_REMOTE=user@otherhost:/srv/attendance-backups ./backup_cron.sh >> logs/backup.log 2>&1
```

- `RETAIN_DAYS` (default 14): archives and pre-migration copies
  (`backups/attendance.db.migrate*`) older than this are deleted.
- `BACKUP_REMOTE`: where each archive is also copied with `scp`. **Set it.**
  A backup on the same disk is lost with that disk. It needs key-based ssh
  from this server's user to the other host (`ssh-copy-id user@otherhost`).
  Without it, every run logs a warning.

## Restore

Stop the app first, and remove the WAL files. If an old `attendance.db-wal`
is left next to a restored database, SQLite replays it into the restored file
and corrupts it.

```bash
cd ~/student
sudo systemctl stop attendance            # or ./stop.sh without systemd

mkdir -p /tmp/restore && tar -xzf backups/attendance-backup-<stamp>.tar.gz -C /tmp/restore
sqlite3 /tmp/restore/database/attendance.db 'PRAGMA quick_check;'   # must print: ok

mv attendance.db attendance.db.before-restore-$(date +%Y%m%d-%H%M%S)
rm -f attendance.db-wal attendance.db-shm
cp /tmp/restore/database/attendance.db attendance.db
cp -r /tmp/restore/student_photos/. student_photos/     # only if photos were lost

sudo systemctl start attendance
```

Postgres: `psql "$DATABASE_URL" < /tmp/restore/database/attendance.sql` into an
empty database, with the app stopped.

Test a restore on a spare machine once in a while. A backup that has never
been restored is a guess.
