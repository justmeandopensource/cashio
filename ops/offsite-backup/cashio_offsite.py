#!/usr/bin/env python3
"""Cashio off-host backups to Backblaze B2.

Runs on the Cashio host as root from systemd timers. Uses only the Python
standard library, plus the `age` binary for encryption. Setup: README.md in
this directory.

Subcommands:
  backup  Dump the live database (same pg_dump flags as the backend's own
          backups), gzip it, encrypt it with age and upload it to B2 under
          daily/. The same file also goes to weekly/ when the newest weekly
          copy is more than 6.5 days old. Every upload carries an Object
          Lock retention date in compliance mode, so it cannot be deleted or
          overwritten before then, by anyone. Afterwards each tier is pruned
          to its newest copies (7 daily, 4 weekly), once their locks expire.
  check   Download the newest daily copy, verify its SHA-1, decrypt it,
          restore it into a throwaway Postgres container (no network) and
          compare row counts per table with the live database. Fails if the
          newest copy is older than MAX_AGE_HOURS.
  status  List the copies in each tier.
  notify  Send a Telegram alert for a failed unit (run by
          cashio-offsite-notify@.service through OnFailure=). Includes the
          error line from that run and the age of the newest copy in B2.

`check --notify` also sends a short success summary, so a missing weekly
message means the alert path itself is broken.

Files in CONF_DIR (/etc/cashio-offsite):
  config.env  B2_KEY_ID, B2_APP_KEY, B2_BUCKET, plus the alert channel:
              TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID, or TELEGRAM_ENV_FILE
              (mode 600)
  age.pub     age recipient (public key) used to encrypt
  age.key     age identity (private key), used by `check` and by the
              round-trip test in `backup` (mode 600)

Restoring by hand:
  age -d -i age.key cashio_<stamp>.sql.gz.age > cashio.sql.gz
  The result is the same .sql.gz format the backend writes, so it can be
  uploaded and restored through the Cashio UI, or piped to psql.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import gzip
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

CONF_DIR = os.environ.get("CASHIO_OFFSITE_CONF", "/etc/cashio-offsite")
CASHIO_DIR = os.environ.get("CASHIO_DIR", "/home/ubuntu/cashio")
DB_CONTAINER = os.environ.get("CASHIO_DB_CONTAINER", "db")
PG_IMAGE = os.environ.get("CASHIO_PG_IMAGE", "postgres:18-alpine")
MAX_AGE_HOURS = 48
DAY_MS = 86_400_000

# tier -> (copies kept, Object Lock retention in days). A tier keeps its newest
# N copies; an older copy is deleted once its lock has expired. Each lock ends
# just before the copy falls out of the tier, so deletion never hits a lock.
#   daily:  every run                                -> any day in the last week
#   weekly: when the newest weekly copy is >6.5 days -> weekly back to ~4 weeks
TIERS: dict[str, tuple[int, int]] = {
    "daily": (7, 6),
    "weekly": (4, 27),
}
WEEKLY_EVERY_MS = int(6.5 * 86_400_000)
# Tiers from the first retention scheme (2026-12-17): no longer written; their
# copies are deleted as their compliance locks expire (yearly: 2036).
LEGACY_TIERS = ("monthly", "yearly")
REQUIRED_CAPS = {"listFiles", "readFiles", "writeFiles", "deleteFiles", "writeFileRetentions"}
DUMP_TRAILER = b"-- PostgreSQL database dump complete"


def log(msg: str) -> None:
    print(msg, flush=True)


def fmt_ms(ms: int | None) -> str:
    if not ms:
        return "-"
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def read_env(path: str) -> dict[str, str]:
    env: dict[str, str] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def run(cmd: list[str], *, data: bytes | None = None, timeout: int = 900) -> bytes:
    proc = subprocess.run(cmd, input=data, capture_output=True, timeout=timeout)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()[-1500:]
        raise RuntimeError(f"`{' '.join(cmd[:4])} ...` failed (exit {proc.returncode}): {err}")
    return proc.stdout


# ---------------------------------------------------------------- B2 client


class B2Error(RuntimeError):
    pass


def http(url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None,
         timeout: int = 120) -> tuple[object, bytes]:
    req = urllib.request.Request(url, data=data, headers=headers or {},
                                 method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.headers, resp.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:500]
        path = urllib.parse.urlsplit(url).path
        raise B2Error(f"{req.method} {path} -> HTTP {e.code}: {detail}") from None


class B2:
    def __init__(self, key_id: str, app_key: str, bucket: str):
        basic = base64.b64encode(f"{key_id}:{app_key}".encode()).decode()
        _, body = http("https://api.backblazeb2.com/b2api/v3/b2_authorize_account",
                       headers={"Authorization": f"Basic {basic}"})
        auth = json.loads(body)
        api = auth["apiInfo"]["storageApi"]
        self.token: str = auth["authorizationToken"]
        self.api_url: str = api["apiUrl"]
        self.download_url: str = api["downloadUrl"]
        self.bucket = bucket

        # v3 puts the key's restrictions directly on storageApi (capabilities,
        # bucketId, bucketName); older shapes nest them under "allowed".
        allowed = api.get("allowed") or api
        missing = REQUIRED_CAPS - set(allowed.get("capabilities") or [])
        if missing:
            raise B2Error(f"application key lacks capabilities: {', '.join(sorted(missing))}")
        buckets = allowed.get("buckets") or (
            [{"id": allowed["bucketId"], "name": allowed.get("bucketName")}] if allowed.get("bucketId") else [])
        match = [b for b in buckets if b.get("name") == bucket]
        if match:
            self.bucket_id: str = match[0]["id"]
        elif not buckets:
            found = self.call("b2_list_buckets", {"accountId": auth["accountId"], "bucketName": bucket})
            if not found.get("buckets"):
                raise B2Error(f"bucket {bucket!r} not found")
            self.bucket_id = found["buckets"][0]["bucketId"]
        else:
            names = [b.get("name") for b in buckets]
            raise B2Error(f"application key is restricted to {names}, not {bucket!r}")

    def call(self, name: str, payload: dict) -> dict:
        _, body = http(f"{self.api_url}/b2api/v3/{name}", data=json.dumps(payload).encode(),
                       headers={"Authorization": self.token, "Content-Type": "application/json"})
        return json.loads(body)

    def upload(self, name: str, data: bytes, lock_days: int) -> dict:
        target = self.call("b2_get_upload_url", {"bucketId": self.bucket_id})
        retain_until = int(time.time() * 1000) + lock_days * DAY_MS
        headers = {
            "Authorization": target["authorizationToken"],
            "X-Bz-File-Name": urllib.parse.quote(name, safe="/"),
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(data)),
            "X-Bz-Content-Sha1": hashlib.sha1(data).hexdigest(),
            "X-Bz-File-Retention-Mode": "compliance",
            "X-Bz-File-Retention-Retain-Until-Timestamp": str(retain_until),
        }
        _, body = http(target["uploadUrl"], data=data, headers=headers, timeout=600)
        info = json.loads(body)
        retention = (info.get("fileRetention") or {}).get("value") or {}
        if retention.get("mode") != "compliance":
            raise B2Error(f"{name} was stored without an Object Lock retention: {info.get('fileRetention')}")
        return info

    def list_versions(self, prefix: str) -> list[dict]:
        files: list[dict] = []
        payload: dict = {"bucketId": self.bucket_id, "prefix": prefix, "maxFileCount": 1000}
        while True:
            page = self.call("b2_list_file_versions", payload)
            files.extend(f for f in page.get("files", []) if f.get("action") == "upload")
            if not page.get("nextFileName"):
                return files
            payload["startFileName"] = page["nextFileName"]
            payload["startFileId"] = page.get("nextFileId")

    def delete(self, f: dict) -> None:
        self.call("b2_delete_file_version", {"fileName": f["fileName"], "fileId": f["fileId"]})

    def download(self, name: str) -> bytes:
        url = (f"{self.download_url}/file/{urllib.parse.quote(self.bucket)}/"
               f"{urllib.parse.quote(name, safe='/')}")
        headers, body = http(url, headers={"Authorization": self.token}, timeout=600)
        expected = headers.get("x-bz-content-sha1")  # type: ignore[attr-defined]
        if expected and expected != "none" and hashlib.sha1(body).hexdigest() != expected:
            raise B2Error(f"{name}: SHA-1 mismatch after download")
        return body


def connect() -> B2:
    cfg = read_env(os.path.join(CONF_DIR, "config.env"))
    return B2(cfg["B2_KEY_ID"], cfg["B2_APP_KEY"], cfg["B2_BUCKET"])


# ---------------------------------------------------------------- database


def db_settings() -> tuple[str, str]:
    env = read_env(os.path.join(CASHIO_DIR, ".env"))
    return env["POSTGRES_USER"], env["POSTGRES_DB"]


def dump_live() -> bytes:
    user, db = db_settings()
    sql = run(["docker", "exec", DB_CONTAINER, "pg_dump", "-U", user, "-d", db,
               "-F", "p", "--no-owner", "--no-acl", "--no-privileges"])
    if DUMP_TRAILER not in sql[-4096:]:
        raise RuntimeError("pg_dump output is missing its completion trailer")
    return sql


def table_counts(psql: list[str]) -> dict[str, int]:
    tables = run(psql + ["-Atc", "select tablename from pg_tables where schemaname = 'public' order by 1"])
    names = tables.decode().split()
    if not names:
        return {}
    query = " union all ".join(f"select '{t}', count(*) from public.\"{t}\"" for t in names)
    out = run(psql + ["-At", "-F", "\t", "-c", query]).decode()
    return {k: int(v) for k, v in (line.split("\t") for line in out.splitlines() if line)}


def live_counts() -> dict[str, int]:
    user, db = db_settings()
    return table_counts(["docker", "exec", DB_CONTAINER, "psql", "-U", user, "-d", db])


def restored_counts(sql: bytes) -> dict[str, int]:
    name = f"cashio-restore-check-{os.getpid()}"
    run(["docker", "run", "-d", "--rm", "--name", name, "--network", "none",
         "-e", "POSTGRES_PASSWORD=check", "-e", "POSTGRES_DB=check", PG_IMAGE])
    try:
        # TCP readiness: the image's init phase runs a socket-only temporary server
        for _ in range(90):
            ready = subprocess.run(["docker", "exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "postgres"],
                                   capture_output=True)
            if ready.returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("scratch Postgres container did not become ready")
        psql = ["docker", "exec", "-i", name, "psql", "-U", "postgres", "-d", "check"]
        run(psql + ["-v", "ON_ERROR_STOP=1", "--single-transaction", "-q", "-o", "/dev/null"], data=sql)
        return table_counts(psql)
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


# ---------------------------------------------------------------- encryption


def encrypt(data: bytes) -> bytes:
    with open(os.path.join(CONF_DIR, "age.pub"), encoding="utf-8") as f:
        recipient = f.read().strip()
    return run(["age", "-r", recipient], data=data)


def decrypt(data: bytes) -> bytes:
    return run(["age", "-d", "-i", os.path.join(CONF_DIR, "age.key")], data=data)


# ---------------------------------------------------------------- commands


def cmd_backup() -> None:
    b2 = connect()
    sql = dump_live()
    gz = gzip.compress(sql, compresslevel=9, mtime=0)
    enc = encrypt(gz)
    if os.path.exists(os.path.join(CONF_DIR, "age.key")) and decrypt(enc) != gz:
        raise RuntimeError("age round-trip check failed: age.pub and age.key do not match")
    log(f"dump {len(sql):,} bytes, gzip {len(gz):,}, encrypted {len(enc):,}")

    now = dt.datetime.now(dt.timezone.utc)
    base = f"cashio_{now.strftime('%Y-%m-%dT%H%MZ')}.sql.gz.age"
    tiers = ["daily"]
    weekly = b2.list_versions("weekly/")
    newest_weekly = max((f["uploadTimestamp"] for f in weekly), default=0)
    if time.time() * 1000 - newest_weekly > WEEKLY_EVERY_MS:
        tiers.append("weekly")
    for tier in tiers:
        name = f"{tier}/{base}"
        info = b2.upload(name, enc, TIERS[tier][1])
        until = info["fileRetention"]["value"].get("retainUntilTimestamp")
        log(f"uploaded {name} ({info.get('contentLength', len(enc)):,} bytes), locked until {fmt_ms(until)}")
    prune(b2)


def retain_until(f: dict) -> int | None:
    return (((f.get("fileRetention") or {}).get("value")) or {}).get("retainUntilTimestamp")


def prune(b2: B2) -> None:
    now_ms = time.time() * 1000
    candidates: list[tuple[dict, str]] = []
    for tier, (keep, _) in TIERS.items():
        files = sorted(b2.list_versions(f"{tier}/"), key=lambda f: f["uploadTimestamp"], reverse=True)
        candidates += [(f, f"beyond the newest {keep} {tier}") for f in files[keep:]]
    for tier in LEGACY_TIERS:
        candidates += [(f, f"retired {tier} tier") for f in b2.list_versions(f"{tier}/")]
    for f, why in candidates:
        until = retain_until(f)
        if until and until > now_ms:
            continue  # still locked; deleted on a later run
        try:
            b2.delete(f)
            log(f"deleted {f['fileName']} ({why})")
        except B2Error as e:
            log(f"WARNING: could not delete {f['fileName']}: {e}")


def cmd_check(notify: bool = False) -> None:
    b2 = connect()
    files = b2.list_versions("daily/")
    if not files:
        raise RuntimeError("no daily backups found in B2")
    newest = max(files, key=lambda f: f["uploadTimestamp"])
    age_h = (time.time() * 1000 - newest["uploadTimestamp"]) / 3_600_000
    log(f"newest daily copy: {newest['fileName']} ({age_h:.1f} h old)")
    if age_h > MAX_AGE_HOURS:
        raise RuntimeError(f"newest daily copy is {age_h:.0f} h old (limit {MAX_AGE_HOURS} h)")

    sql = gzip.decompress(decrypt(b2.download(newest["fileName"])))
    if DUMP_TRAILER not in sql[-4096:]:
        raise RuntimeError("decrypted dump is missing its completion trailer")
    restored = restored_counts(sql)
    live = live_counts()

    problems = []
    for table in sorted(set(live) | set(restored)):
        lv, rv = live.get(table), restored.get(table)
        log(f"  {table:<24} live {lv if lv is not None else '-':>7}  restored {rv if rv is not None else '-':>7}")
        if rv is None:
            problems.append(f"{table}: missing from the backup")
        elif lv is not None and (abs(lv - rv) > max(50, lv * 0.05) or (lv > 0 and rv == 0)):
            problems.append(f"{table}: live {lv} vs restored {rv}")
    if problems:
        raise RuntimeError("restore check failed: " + "; ".join(problems))
    log(f"restore check passed: {len(restored)} tables, {sum(restored.values()):,} rows")

    if notify:
        tiers = {t: len(b2.list_versions(f"{t}/")) for t in TIERS}
        txn = restored.get("transactions")
        lines = [
            "✅ Cashio · weekly restore check passed",
            f"Host {socket.gethostname()} · {now_utc()}",
            "",
            f"Newest copy: {newest['fileName']}",
            f"Age {age_h:.1f} h · {newest.get('contentLength', 0):,} bytes",
            f"Restored {len(restored)} tables, {sum(restored.values()):,} rows, all matching live"
            + (f" ({txn:,} transactions)" if txn is not None else ""),
            "Copies in B2: " + ", ".join(f"{t} {n}" for t, n in tiers.items()),
        ]
        try:
            send_telegram("\n".join(lines))
        except Exception as e:  # noqa: BLE001 - a missed heartbeat is noticed by its absence
            log(f"WARNING: {e}")


# ---------------------------------------------------------------- alerts

# Alerts go to Telegram through the Bot API. The channel is set in config.env,
# in one of two ways (see README "Alerts"):
#   TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID   explicit bot and chat (ids comma-separated)
#   TELEGRAM_ENV_FILE=/path/.env            reuse another bot's env file holding
#                                           TG_BOT_TOKEN and OWNER_TG_USER_ID or
#                                           ALLOWED_TG_USER_IDS (the rb1n layout)
# With neither set there is no alert channel: `notify` fails (visible in the
# journal) and `status` says so.
JOBS = {
    "cashio-offsite-backup.service": ("daily off-host backup", "Backup to Backblaze B2"),
    "cashio-offsite-check.service": ("weekly restore check", "Restore of the newest B2 copy"),
}


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def alert_channel() -> tuple[str, list[str], str]:
    """(bot token, chat ids, description). Raises if no channel is configured."""
    cfg = read_env(os.path.join(CONF_DIR, "config.env"))
    if cfg.get("TELEGRAM_BOT_TOKEN") and cfg.get("TELEGRAM_CHAT_ID"):
        chats = [c.strip() for c in cfg["TELEGRAM_CHAT_ID"].split(",") if c.strip()]
        return cfg["TELEGRAM_BOT_TOKEN"], chats, "Telegram (bot in config.env)"
    env_file = cfg.get("TELEGRAM_ENV_FILE")
    if env_file:
        if not os.path.exists(env_file):
            raise RuntimeError(f"TELEGRAM_ENV_FILE {env_file} does not exist")
        env = read_env(env_file)
        ids = env.get("OWNER_TG_USER_ID") or env.get("ALLOWED_TG_USER_IDS") or ""
        chats = [c.strip() for c in ids.split(",") if c.strip()]
        if not env.get("TG_BOT_TOKEN") or not chats:
            raise RuntimeError(f"{env_file} lacks TG_BOT_TOKEN or OWNER_TG_USER_ID/ALLOWED_TG_USER_IDS")
        return env["TG_BOT_TOKEN"], chats, f"Telegram (bot from {env_file})"
    raise RuntimeError("no alert channel configured: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID, "
                       "or TELEGRAM_ENV_FILE, in config.env")


def send_telegram(text: str) -> None:
    token, chats, _ = alert_channel()
    for chat in chats:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                resp.read()
        except urllib.error.HTTPError as e:  # never echo the URL: it holds the token
            raise RuntimeError(f"Telegram send to {chat} failed: HTTP {e.code} "
                               f"{e.read().decode('utf-8', 'replace')[:200]}") from None
        except urllib.error.URLError as e:
            raise RuntimeError(f"Telegram send to {chat} failed: {e.reason}") from None


def unit_error(unit: str) -> str:
    """The ERROR line (or last lines) from the unit's most recent run."""
    inv = subprocess.run(["systemctl", "show", "-p", "InvocationID", "--value", unit],
                         capture_output=True, text=True).stdout.strip()
    cmd = ["journalctl", "-o", "cat", "--no-pager"]
    cmd += [f"_SYSTEMD_INVOCATION_ID={inv}"] if inv else ["-u", unit, "-n", "30"]
    lines = [ln for ln in subprocess.run(cmd, capture_output=True, text=True).stdout.splitlines()
             if ln.strip() and not ln.startswith(("Starting ", "Finished "))]
    errors = [ln.removeprefix("ERROR: ") for ln in lines if ln.startswith("ERROR: ")]
    if errors:
        return errors[-1]
    return "\n".join(lines[-3:]) or "(no log output found)"


def newest_copy_line() -> str:
    try:
        files = connect().list_versions("daily/")
    except Exception as e:  # noqa: BLE001 - best effort; B2 may be the thing that is broken
        return f"Newest copy in B2: unknown ({str(e)[:120]})"
    if not files:
        return "Newest copy in B2: none found"
    newest = max(files, key=lambda f: f["uploadTimestamp"])
    age_h = (time.time() * 1000 - newest["uploadTimestamp"]) / 3_600_000
    return f"Newest copy in B2: {newest['fileName'].removeprefix('daily/')} ({age_h:.1f} h old)"


def cmd_notify(unit: str, test: bool) -> None:
    title, what = JOBS.get(unit, (unit, unit))
    short = unit.removesuffix(".service")
    lines = [
        ("🧪 TEST · " if test else "") + f"🔴 Cashio · {title} FAILED",
        f"Host {socket.gethostname()} · {now_utc()}",
        f"{what} ({unit})",
        "",
        "Error:",
        unit_error(unit),
        "",
        newest_copy_line(),
        "",
        f"Retry: sudo systemctl start {unit}",
        f"Logs:  journalctl -u {short} -n 50",
    ]
    send_telegram("\n".join(lines))
    log("alert sent")


def cmd_status() -> None:
    try:
        log(f"alerts: {alert_channel()[2]}")
    except RuntimeError as e:
        log(f"alerts: NOT CONFIGURED ({e})")
    b2 = connect()
    for tier in (*TIERS, *LEGACY_TIERS):
        files = sorted(b2.list_versions(f"{tier}/"), key=lambda f: f["uploadTimestamp"])
        if tier in LEGACY_TIERS and not files:
            continue
        label = " (retired: deleted when the lock expires)" if tier in LEGACY_TIERS else ""
        log(f"{tier}: {len(files)} copies{label}")
        for f in files:
            until = retain_until(f)
            log(f"  {f['fileName']:<52} {f.get('contentLength', 0):>9,} B  "
                f"uploaded {fmt_ms(f['uploadTimestamp'])}  locked until {fmt_ms(until)}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Cashio off-host backups to Backblaze B2")
    parser.add_argument("command", choices=["backup", "check", "status", "notify"])
    parser.add_argument("unit", nargs="?", help="notify: the failed systemd unit")
    parser.add_argument("--notify", action="store_true", help="check: send a Telegram summary on success")
    parser.add_argument("--test", action="store_true", help="notify: mark the alert as a test")
    args = parser.parse_args()
    if args.command == "notify" and not args.unit:
        parser.error("notify needs the failed unit name")
    try:
        if args.command == "backup":
            cmd_backup()
        elif args.command == "check":
            cmd_check(notify=args.notify)
        elif args.command == "status":
            cmd_status()
        else:
            cmd_notify(args.unit, args.test)
    except Exception as e:  # noqa: BLE001 - one line in the journal, non-zero exit for OnFailure
        log(f"ERROR: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
