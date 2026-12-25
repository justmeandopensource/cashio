# Cashio off-host backups (Backblaze B2)

The Cashio database is backed up off the host every night:
- each copy is encrypted with [age](https://age-encryption.org);
- copies are stored in a private Backblaze B2 bucket with Object Lock;
- a weekly check restores the newest copy into a throwaway Postgres container and compares it with the live database;
- failures, and a weekly success summary, are sent to Telegram.

This sits alongside the backend's own backups (Profile → Database Backups, see `BACKUP_RESTORE.md`). Those stay on the host in the `backups_data` volume. This job does not replace them; it covers losing the host.

## Files

| File | Purpose |
|---|---|
| `cashio_offsite.py` | `backup`, `check`, `status` and `notify` commands. Uses only the Python standard library, plus the `age` binary |
| `cashio-offsite-backup.service` / `.timer` | Runs `backup` daily at 02:30 UTC |
| `cashio-offsite-check.service` / `.timer` | Runs `check --notify` on Sundays at 04:00 UTC |
| `cashio-offsite-notify@.service` | Failure alert, started through `OnFailure=` by both services |

## How it works

**`backup`:**
1. Runs `pg_dump` inside the database container, with the same flags as the backend's backups (plain SQL, `--no-owner --no-acl --no-privileges`).
2. Checks the dump is complete, gzips it and encrypts it to the age public key.
3. If the private key is present, verifies that the encrypted file decrypts back to the same bytes.
4. Uploads it to `daily/`, and also to `weekly/` when the newest weekly copy is more than 6.5 days old.
5. Prunes each tier to its newest copies, deleting older ones once their locks have expired.

**`check`:**
1. Fails if the newest daily copy is older than 48 hours.
2. Downloads that copy, verifies its SHA-1, decrypts it and restores it with `ON_ERROR_STOP` into a `postgres:18-alpine` container with no network.
3. Compares row counts per table with the live database. Every table in the `public` schema counts, including `alembic_version` (one row: the schema revision, present since Cashio 26.5.0). A copy taken before the upgrade to 26.5.0 does not have that table, so the check reports it as missing from the backup; run a backup right after that upgrade (`sudo systemctl start cashio-offsite-backup.service`) so the newest copy has it.

**Retention:** each copy is uploaded with a compliance-mode Object Lock retention date. Until that date nobody can delete or overwrite it: not the host, not the application key, not the account owner.

| Tier | Written | Copies kept | Locked for | Reach |
|---|---|---|---|---|
| `daily/` | Every run | 7 | 6 days | Any day in the last week |
| `weekly/` | When the newest weekly copy is more than 6.5 days old | 4 | 27 days | One copy a week, back to about 4 weeks |

- Pruning is by count: a tier keeps its newest N copies whatever their age. If backups stop, the last good copies stay.
- Each lock ends just before its copy drops out of the tier, so pruning never runs into a lock.
- At most 11 copies of about 250 KB each (December 2026), far below the B2 free 10 GB.

**Retired tiers.** The first scheme (2026-12-17) also wrote `monthly/` (locked 366 days) and `yearly/` (locked 10 years). Their compliance locks can't be shortened. No new copies go there, and the script deletes the existing ones as their locks expire (the yearly copy in 2036).

## Host assumptions

The defaults match the standard Cashio Docker Compose deployment. Override them with environment variables in the service units (`Environment=`) if a host differs.

| Assumption | Default | Override |
|---|---|---|
| Cashio checkout with its `.env` (`POSTGRES_USER`, `POSTGRES_DB`) | `/home/ubuntu/cashio` | `CASHIO_DIR` |
| Database container name | `db` | `CASHIO_DB_CONTAINER` |
| Image for the restore check (match the live major version) | `postgres:18-alpine` | `CASHIO_PG_IMAGE` |
| Config directory | `/etc/cashio-offsite` | `CASHIO_OFFSITE_CONF` |

Also required:
- systemd
- python3 (3.9 or later)
- docker, run as root by the units
- the `age` package
- outbound HTTPS to `api.backblazeb2.com` and `api.telegram.org`

## First-time setup on a new host

### 1. Backblaze B2 (once per account)

1. Create an account at <https://www.backblaze.com/sign-up/b2-cloud-storage-backup-archive>.
   - Choose the region at sign-up. It cannot be changed later; the current account uses EU Central.
   - No card is needed for the free 10 GB.
2. Create a bucket:
   - **Private**
   - **Object Lock: Enable**
   - Name at least 6 characters, unique across B2. The current bucket is `cashio-backups`.
3. Create an application key (**Application Keys → Add a New Application Key**):
   - restricted to that bucket only;
   - **Read and Write** access;
   - no name prefix and no expiry.

   The script checks at start-up that the key has `listFiles`, `readFiles`, `writeFiles`, `deleteFiles` and `writeFileRetentions`.

To reuse an existing bucket on a new host, skip to step 2 and use the same bucket, key and age key pair. The new host then continues the same backup history.

### 2. age key pair (once; reuse it on every host)

Generate the key on a trusted machine, not on the server, and store it in two places off the server: the password manager and the login keyring.

```bash
nix shell nixpkgs#age -c sh -c 'age-keygen 2>/dev/null | secret-tool store --label="Cashio offsite backup age private key" service cashio-offsite account age-key'
secret-tool lookup service cashio-offsite account age-key | nix shell nixpkgs#age -c age-keygen -y   # prints the public key
```

**Without the private key, the backups cannot be decrypted.** The current public key is `age1tmntjtd79jzcjh3fvfz8h853y0dzcpzw2am04ewmtf8yuywh2enslcrgdu`.

### 3. Alert channel (Telegram)

Choose one option. Both go into `config.env`.

**A. Dedicated bot (the usual choice on a new host):**
1. Create a bot with [@BotFather](https://t.me/BotFather) and keep its token.
2. Send the bot any message.
3. Find your chat id: open `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and read `message.chat.id`.

```
TELEGRAM_BOT_TOKEN=123456:ABC...
TELEGRAM_CHAT_ID=123456789          # comma-separate several ids
```

**B. Reuse another bot's env file.** This is how oci-arm is set up: it reuses rb1n's bot, so alerts land in the rb1n chat. The file must hold `TG_BOT_TOKEN` and `OWNER_TG_USER_ID` (or `ALLOWED_TG_USER_IDS`). Only those variables are read.

```
TELEGRAM_ENV_FILE=/home/ubuntu/rb1n/.env
```

**With neither option set:**
- backups and checks still run;
- `notify` fails, which is visible only in `journalctl -u 'cashio-offsite-notify@*'`;
- `status` prints `alerts: NOT CONFIGURED`;
- the weekly ✅ summary is skipped with a warning in the check's journal.

### 4. Install on the host

The B2 key and the Telegram token go in through the keyring and stdin, so they never appear in shell history or command arguments. Store them in the keyring first:

```bash
secret-tool store --label="Cashio offsite B2 key ID" service cashio-offsite account b2-key-id
secret-tool store --label="Cashio offsite B2 application key" service cashio-offsite account b2-app-key
```

Then, from the repo root on the laptop:

```bash
HOST=ubuntu@<host>
BUCKET=cashio-backups
PUB=age1tmntjtd79jzcjh3fvfz8h853y0dzcpzw2am04ewmtf8yuywh2enslcrgdu

ssh $HOST 'sudo apt-get install -y age && sudo install -d -m 700 /etc/cashio-offsite'

# config.env: B2 credentials plus the alert line (option A or B from step 3)
{ printf 'B2_KEY_ID=%s\nB2_APP_KEY=%s\nB2_BUCKET=%s\n' \
    "$(secret-tool lookup service cashio-offsite account b2-key-id)" \
    "$(secret-tool lookup service cashio-offsite account b2-app-key)" "$BUCKET"
  echo 'TELEGRAM_ENV_FILE=/home/ubuntu/rb1n/.env'   # or TELEGRAM_BOT_TOKEN=... and TELEGRAM_CHAT_ID=...
} | ssh $HOST 'sudo sh -c "umask 077; cat > /etc/cashio-offsite/config.env"'

# age keys: the private key is needed for the restore check
secret-tool lookup service cashio-offsite account age-key | ssh $HOST 'sudo sh -c "umask 077; cat > /etc/cashio-offsite/age.key"'
echo "$PUB" | ssh $HOST 'sudo sh -c "cat > /etc/cashio-offsite/age.pub; chmod 644 /etc/cashio-offsite/age.pub"'

# script and units
scp ops/offsite-backup/cashio_offsite.py ops/offsite-backup/*.service ops/offsite-backup/*.timer $HOST:/tmp/
ssh $HOST 'sudo install -D -m 755 /tmp/cashio_offsite.py /opt/cashio-offsite/cashio_offsite.py \
  && sudo install -m 644 /tmp/cashio-offsite-*.service /tmp/cashio-offsite-*.timer /etc/systemd/system/ \
  && rm /tmp/cashio_offsite.py /tmp/cashio-offsite-* \
  && sudo systemctl daemon-reload'
```

Resulting layout on the host:

```
/opt/cashio-offsite/cashio_offsite.py
/etc/cashio-offsite/config.env   600  B2_KEY_ID, B2_APP_KEY, B2_BUCKET, alert channel
/etc/cashio-offsite/age.pub      644  age recipient (public key)
/etc/cashio-offsite/age.key      600  age identity (private key)
/etc/systemd/system/cashio-offsite-{backup,check}.{service,timer}
/etc/systemd/system/cashio-offsite-notify@.service
```

### 5. First run and verification

```bash
sudo python3 /opt/cashio-offsite/cashio_offsite.py status              # alert channel + bucket contents
sudo systemctl start cashio-offsite-backup.service                     # first upload
sudo systemctl start cashio-offsite-check.service                      # restore check + ✅ Telegram summary
sudo python3 /opt/cashio-offsite/cashio_offsite.py notify cashio-offsite-backup.service --test   # 🧪 test alert
sudo systemctl enable --now cashio-offsite-backup.timer cashio-offsite-check.timer
systemctl list-timers 'cashio-offsite-*'
```

## Updating the script or units

```bash
scp ops/offsite-backup/cashio_offsite.py ops/offsite-backup/*.service ops/offsite-backup/*.timer ubuntu@oci-arm:/tmp/
ssh ubuntu@oci-arm 'sudo install -m 755 /tmp/cashio_offsite.py /opt/cashio-offsite/cashio_offsite.py \
  && sudo install -m 644 /tmp/cashio-offsite-*.service /tmp/cashio-offsite-*.timer /etc/systemd/system/ \
  && rm /tmp/cashio_offsite.py /tmp/cashio-offsite-* && sudo systemctl daemon-reload'
```

## Alerts

**On failure of either service**, `cashio-offsite-notify@.service` sends a message containing:
- 🔴 the job name, the host and the time
- the `ERROR:` line from that run
- the age of the newest copy in B2
- retry and log commands

**After each successful weekly check**, a ✅ summary is sent: the newest copy and its age, the tables and rows restored, and the number of copies per tier. **If the Sunday ✅ message stops arriving, the alert path itself is broken.**

## Operate

```bash
sudo systemctl start cashio-offsite-backup.service     # back up now
sudo systemctl start cashio-offsite-check.service      # restore check now (sends the ✅ summary)
sudo python3 /opt/cashio-offsite/cashio_offsite.py status
journalctl -u cashio-offsite-backup -u cashio-offsite-check -n 50
journalctl -u 'cashio-offsite-notify@*' -n 20          # alert delivery
systemctl list-timers 'cashio-offsite-*'
```

## Restore from B2

1. Download a copy:
   - from the B2 web console (Browse Files), or
   - with the `b2` CLI.
2. Decrypt it with the private key:
   ```bash
   secret-tool lookup service cashio-offsite account age-key > /tmp/age.key   # or paste from the password manager
   age -d -i /tmp/age.key cashio_<stamp>.sql.gz.age > cashio_<stamp>.sql.gz && rm /tmp/age.key
   ```
3. The result is the same `.sql.gz` format the backend writes. Restore it either way:
   - Upload it in the Cashio UI (Profile → Database Backups) and restore from there. This is the safe path: it validates the dump in a scratch database, upgrades it to the running Cashio's schema there, and saves the current data first. A copy made by a newer Cashio than the one running is refused.
   - Or, if the backend cannot run, put it in the CLI's backup directory (`backups/` at the repo root, or `BACKUP_DIR` from `.env`) and run `./cashio-backup restore <file>` (see `BACKUP_RESTORE.md`), then restart the backend: it upgrades the restored schema at startup.
