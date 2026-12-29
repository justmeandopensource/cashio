# Backup & Restore — Cashio

## Off-Host Backups (Backblaze B2)

The backups described below stay on the Cashio host, in the `backups_data` Docker volume. They do not survive losing the host. Nothing creates them on a schedule: they are made on demand, from the UI or the CLI. The `/api/system/*` backup and restore API needs a browser login (JWT); API tokens get 401. Scheduled backups are off-host only.

Separately, a host-level systemd job copies the database off the host every night:
- encrypted with age;
- stored in a Backblaze B2 bucket with Object Lock (daily and weekly tiers);
- a weekly restore check proves the copies restore;
- failures and a weekly summary are alerted on Telegram.

It is **not** part of Docker Compose and is **not** set up automatically on a new host. See **[`ops/offsite-backup/README.md`](ops/offsite-backup/README.md)** for setup, alerts, operation and restoring from B2.

## Backup Format

All backups use **`.sql.gz`** — plain SQL compressed with gzip.

- **Plain SQL** (`pg_dump -F p`): fully portable across PostgreSQL versions. No pg_restore needed.
- **gzip compressed**: small file size with universal tooling (`gunzip`, `gzip -d`, Python `gzip`).

## Backup via UI

1. Go to **Profile → Database Backups**.
2. Click **Create Backup**.
3. Wait for confirmation. The backup file appears in the list.

## Restore via UI

1. Go to **Profile → Database Backups**.
2. Select a backup file and click the **Restore** button.
3. Confirm the operation.
4. When restore completes, a modal appears with **"Go to Login"** and the name of the pre-restore backup.
5. Log in again with your credentials.

### How a UI/API restore works

The restore never touches the current database until the backup has loaded and checked out:

1. **Read and check the file.** It must be valid gzip, end with pg_dump's `-- PostgreSQL database dump complete` marker (so a truncated file is refused), and contain no `\connect` (dumps made with `pg_dump --create` or `pg_dumpall` are refused).
2. **Load into a scratch database** `<db>_restore_<timestamp>` with `psql -v ON_ERROR_STOP=1 --single-transaction`. Any SQL error stops the load.
3. **Validate the scratch copy:** the core tables exist and there is at least one user.
4. **Upgrade the scratch copy to the current schema** (the status shows "Updating restored data to the current schema..."), with the same migrations the backend runs at startup. Then every table and column the current code expects must exist.
   - A backup taken with this Cashio version is already current.
   - A backup from an older version is upgraded.
   - A backup from before Cashio 26.5.0 has no schema revision. It is accepted if its schema is the one Cashio 26.4.0 had (as in production, or as 26.4.0 creates it); see `SETUP.md`, "Databases from before 26.5.0".
   - **Refused:** a backup made by a newer Cashio than the one running ("The backup was made by a newer Cashio than this one"), and a pre-26.5.0 backup with any other schema ("The backup's schema cannot be upgraded to this Cashio's", followed by the differences).
   - **Also refused:** a backup from before 26.7.0 that holds a malformed money row, for example a transaction with no amount. The message names the table, the rule and the row ids. Restore the backup with the Cashio version that made it, correct the rows there and take a new backup; see `SETUP.md`, "Rows the upgrade refuses".
5. **Back up the current database** to `cashio_backup_<timestamp>_pre-restore.sql.gz` in the backups list. If this fails, the restore stops.
6. **Swap by rename** in one transaction: the current database becomes `<db>_old_<timestamp>` and the scratch database takes its name.

If any step before the swap fails, the scratch database is dropped, the status shows **Restore failed** with the reason, and the current data is unchanged. While a restore runs, every other request gets **503** (the status endpoint excepted), the nightly NAV update is skipped, and a second backup or restore gets **409**. The swap itself takes a few seconds.

The replaced database is kept as `<db>_old_<timestamp>` until the next successful restore, which drops it. To undo a restore quickly, either restore the `_pre-restore` backup from the UI, or rename back:

```bash
docker compose stop backend
docker exec db psql -U "$POSTGRES_USER" -d postgres -1 \
  -c 'ALTER DATABASE "<db>" RENAME TO "<db>_bad"' \
  -c 'ALTER DATABASE "<db>_old_<timestamp>" RENAME TO "<db>"'
docker compose start backend
```

Idempotency keys are restored with the rest of the data. A write made after the backup was taken is gone, and so is its key: a client that sends that request again saves it again.

The audit log is restored too, as it was when the backup was taken, and the restore itself adds nothing to it. The entries made since then are in the pre-restore backup and in `<db>_old_<timestamp>`. A backup from before 26.9.0 has no log; it starts empty.

The pre-restore backups are ordinary backup files; delete them from the list when no longer needed.

## CLI Usage

The `./cashio-backup` wrapper routes all commands through the PostgreSQL container. No host-side PostgreSQL client is needed — only `docker` or `podman`.

```
./cashio-backup backup              Create a backup
./cashio-backup list                List available backups
./cashio-backup restore <file>      Restore from a backup
./cashio-backup delete <file>       Delete a backup
./cashio-backup verify              Check system prerequisites
```

> ⚠️ `./cashio-backup restore` does **not** use the safe flow above yet: it drops the database before loading the dump, takes no pre-restore backup, and a broken dump leaves a partial database. Prefer the UI restore whenever the backend is running, and take a backup first.

**Restart the backend after a CLI restore** (`./cashio-stack restart backend`, or restart the local dev server). The CLI loads the dump as it is; the schema upgrade happens when the backend starts. If the restored backup cannot be upgraded (it is from a newer Cashio, or from before 26.5.0 with an unknown schema), the backend refuses to start and logs why; restore a different backup.

### Disaster Recovery

If you cannot log in (e.g., database corruption, lost credentials):

```bash
./cashio-backup restore cashio_backup_2025-01-01_12-00-00.sql.gz
```

The CLI does **not** require JWT authentication — it connects directly via the container.

## Post-Restore

After a successful restore:

1. Your existing session tokens are invalidated (database changed).
2. A **"Restore Complete"** modal appears in the UI.
3. Click **"Go to Login"** to navigate to the login page and sign in.
4. Check the restored data with the integrity report, once per ledger: `GET /ledger/{ledger_id}/integrity` (browser login or API token). It is read-only. `"ok": true` means no errors; warnings list known legacy quirks and rounding differences. Compare `summary.by_code` with a report taken before the restore: new errors mean the restored copy differs from what was expected. See `CLAUDE.md`, "Integrity report", for what each check means.

## Version Portability

**Cashio versions.** A backup restores onto the same Cashio version or a newer one: the restore upgrades its schema. It does not restore onto an older Cashio than the one that made it. To go back to an older Cashio, use a backup taken with that version (for example the one taken before the upgrade).

**PostgreSQL versions.** Because backups use plain SQL (`pg_dump -F p`), they restore onto the same or a newer PostgreSQL version: you can back up from PostgreSQL 16 and restore to PostgreSQL 18. A dump made by a newer major version may use syntax an older server rejects; the UI restore then fails cleanly and leaves the current data unchanged.

## No Host Binaries Needed

All `pg_dump` and `psql` commands run **inside** the PostgreSQL container. The only requirement on the host is `docker` or `podman` with the `compose` plugin.
