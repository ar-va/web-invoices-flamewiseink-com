"""Nightly encrypted backups to a private Cloudflare R2 bucket.

No Flask in here: app.py decides when to run and records the result. Each backup is a tar.gz of the
database and the uploads, encrypted with BACKUP_PASSPHRASE before it leaves the NAS. Without that
passphrase a backup cannot be opened by anyone, so keep it somewhere other than the NAS.

Command line (Portainer -> Containers -> invoices -> Console):
  python backup.py list                        backups in the bucket
  python backup.py restore latest /data/out    download, decrypt and check a backup into a new folder
  python backup.py copy /data/copy.db          safe local copy of the live database
"""
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import NamedTuple
from urllib.parse import quote, urlsplit

import requests
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

PREFIX = "nightly/"
HOUR = 3                                # studio time
RETRY_AFTER = timedelta(hours=1)        # after a failed try
STALE_AFTER = timedelta(hours=36)       # Settings shows "overdue"
ALERT_AFTER = timedelta(hours=26)       # last good backup older than this: email the admins
ALERT_EVERY = timedelta(hours=24)
MIN_PASSPHRASE = 20
TIMEOUT = (10, 60)                      # connect, then each read/write

MAGIC = b"FWBK1\n"
SALT, NONCE, TAG = 16, 12, 16
HEADER = len(MAGIC) + SALT + NONCE
CHUNK = 1024 * 1024
COUNTED = ("invoices", "payments", "clients")


class BackupError(Exception):
    """Something the admin can act on; the message is shown on the Settings page."""


# --------------------------------------------------------------------------
# Settings (Portainer environment variables only: never in the database, so never inside a backup)
# --------------------------------------------------------------------------

class Config(NamedTuple):
    endpoint: str
    bucket: str
    key_id: str
    secret: str
    passphrase: str


ENV = {"endpoint": "BACKUP_R2_ENDPOINT", "bucket": "BACKUP_R2_BUCKET", "key_id": "BACKUP_R2_ACCESS_KEY_ID",
       "secret": "BACKUP_R2_SECRET_ACCESS_KEY", "passphrase": "BACKUP_PASSPHRASE"}


def config_from(env):
    """(Config, "") when ready; (None, "") when not set up at all; (None, problem) when set up wrong."""
    vals = {k: env.get(name, "").strip() for k, name in ENV.items()}
    missing = [ENV[k] for k, v in vals.items() if not v]
    if len(missing) == len(ENV):
        return None, ""
    if missing:
        return None, "Missing in Portainer: " + ", ".join(missing)
    vals["endpoint"] = vals["endpoint"].rstrip("/")
    url = urlsplit(vals["endpoint"])
    local = url.hostname in ("127.0.0.1", "localhost")
    if not url.hostname or url.path or not (url.scheme == "https" or (url.scheme == "http" and local)):
        return None, "BACKUP_R2_ENDPOINT must look like https://<account id>.r2.cloudflarestorage.com"
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", vals["bucket"]):
        return None, "BACKUP_R2_BUCKET must be the bucket's name only"
    if len(vals["passphrase"]) < MIN_PASSPHRASE:
        return None, f"BACKUP_PASSPHRASE must be at least {MIN_PASSPHRASE} characters"
    return Config(**vals), ""


# --------------------------------------------------------------------------
# When to run (pure; every datetime is timezone-aware)
# --------------------------------------------------------------------------

def _not_future(stamp, now):
    """Ignore a stamp from the future, so a wrong NAS clock can't switch backups off."""
    return stamp if stamp and stamp <= now else None


def last_slot(now):
    """The most recent 3:00 at or before now, in now's time zone."""
    slot = now.replace(hour=HOUR, minute=0, second=0, microsecond=0)
    if slot > now:
        slot -= timedelta(days=1)
    return slot.astimezone(timezone.utc)


def is_due(now, last_ok, last_try):
    last_ok, last_try = _not_future(last_ok, now), _not_future(last_try, now)
    if last_ok and last_ok >= last_slot(now):
        return False
    failed = last_try and (not last_ok or last_try > last_ok)
    return not (failed and now - last_try < RETRY_AFTER)


def is_stale(now, last_ok):
    last_ok = _not_future(last_ok, now)
    return not last_ok or now - last_ok > STALE_AFTER


def should_alert(now, last_ok, last_alert):
    last_ok, last_alert = _not_future(last_ok, now), _not_future(last_alert, now)
    if last_ok and now - last_ok <= ALERT_AFTER:
        return False
    return not last_alert or now - last_alert >= ALERT_EVERY


# --------------------------------------------------------------------------
# Database copy and archive
# --------------------------------------------------------------------------

def _close(con):
    if con is not None:
        con.close()


def copy_db(src, dst):
    """Consistent copy of a database that is in use. A plain file copy can miss what is still in the -wal file."""
    if not os.path.exists(src):
        raise BackupError(f"No database at {src}")
    if os.path.exists(dst):
        raise BackupError(f"{dst} already exists")
    a = b = None
    try:
        a = sqlite3.connect(f"file:{quote(os.path.abspath(src))}?mode=rw", uri=True, timeout=15)
        b = sqlite3.connect(dst)
        a.backup(b)
        b.execute("PRAGMA journal_mode=DELETE")     # one self-contained file; the app switches WAL back on
    finally:
        _close(b)
        _close(a)
    os.chmod(dst, 0o600)


def check_db(path):
    """Raise unless the database is sound. Returns how many rows the main tables hold."""
    con = None
    try:
        con = sqlite3.connect(f"file:{quote(os.path.abspath(path))}?mode=rw", uri=True)
        result = con.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise BackupError(f"Database check failed: {result}")
        return {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in COUNTED}
    except sqlite3.Error as e:
        raise BackupError(f"Database check failed: {e}") from e
    finally:
        _close(con)


def make_archive(data_dir, work, made_at, version):
    """Write work/backup.tar.gz (manifest, database, uploads). Returns (path, manifest)."""
    db = os.path.join(work, "invoices.db")
    copy_db(os.path.join(data_dir, "invoices.db"), db)
    uploads, files = os.path.join(data_dir, "uploads"), {}
    for folder, _dirs, names in os.walk(uploads):
        for name in names:
            full = os.path.join(folder, name)
            if os.path.isfile(full) and not os.path.islink(full):
                files["uploads/" + os.path.relpath(full, uploads).replace(os.sep, "/")] = full
    manifest = {"made_at": made_at, "app_version": version, "rows": check_db(db), "uploads": len(files)}
    man = os.path.join(work, "manifest.json")
    with open(man, "w") as f:
        json.dump(manifest, f, indent=1)
    out = os.path.join(work, "backup.tar.gz")
    with tarfile.open(out, "w:gz") as tar:
        tar.add(man, "manifest.json")
        tar.add(db, "invoices.db")
        for arcname, full in sorted(files.items()):
            tar.add(full, arcname)
    return out, manifest


# --------------------------------------------------------------------------
# Encryption: AES-256-GCM, key from the passphrase with scrypt
# --------------------------------------------------------------------------

def _cipher(passphrase, salt, nonce, tag=None):
    key = hashlib.scrypt(passphrase.encode(), salt=salt, n=2 ** 15, r=8, p=1, maxmem=64 * 1024 * 1024, dklen=32)
    return Cipher(algorithms.AES(key), modes.GCM(nonce, tag))


def encrypt(src, dst, passphrase):
    header = MAGIC + os.urandom(SALT) + os.urandom(NONCE)
    enc = _cipher(passphrase, header[len(MAGIC):-NONCE], header[-NONCE:]).encryptor()
    enc.authenticate_additional_data(header)
    with open(src, "rb") as i, open(dst, "wb") as o:
        o.write(header)
        while chunk := i.read(CHUNK):
            o.write(enc.update(chunk))
        o.write(enc.finalize())
        o.write(enc.tag)


def decrypt(src, dst, passphrase):
    """Decrypt src to dst. dst is removed again unless every byte is authentic."""
    size = os.path.getsize(src)
    try:
        with open(src, "rb") as i, open(dst, "wb") as o:
            header = i.read(HEADER)
            left = size - HEADER - TAG
            if left < 0 or not header.startswith(MAGIC):
                raise BackupError("This file is not an invoices backup")
            i.seek(size - TAG)
            tag = i.read(TAG)
            i.seek(HEADER)
            dec = _cipher(passphrase, header[len(MAGIC):-NONCE], header[-NONCE:], tag).decryptor()
            dec.authenticate_additional_data(header)
            while left:
                chunk = i.read(min(CHUNK, left))
                if not chunk:
                    raise BackupError("The backup file is cut short")
                left -= len(chunk)
                o.write(dec.update(chunk))
            o.write(dec.finalize())
    except InvalidTag:
        _remove(dst)
        raise BackupError("Wrong passphrase, or the backup file is damaged") from None
    except BaseException:
        _remove(dst)
        raise


def _remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def restore(enc_path, dest, passphrase):
    """Decrypt and check a backup into a new folder. Never touches live data. Returns the manifest."""
    if os.path.exists(dest) and (not os.path.isdir(dest) or os.listdir(dest)):
        raise BackupError(f"{dest} already exists and isn't empty")
    with tempfile.TemporaryDirectory() as work:
        plain = os.path.join(work, "backup.tar.gz")
        decrypt(enc_path, plain, passphrase)
        os.makedirs(dest, mode=0o700, exist_ok=True)
        with tarfile.open(plain, "r:gz") as tar:
            tar.extractall(dest, filter="data")
    with open(os.path.join(dest, "manifest.json")) as f:
        manifest = json.load(f)
    rows = check_db(os.path.join(dest, "invoices.db"))
    if rows != manifest["rows"]:
        raise BackupError(f"Backup is incomplete: expected {manifest['rows']}, found {rows}")
    found = sum(len(names) for _f, _d, names in os.walk(os.path.join(dest, "uploads")))
    if found != manifest["uploads"]:
        raise BackupError(f"Backup is incomplete: expected {manifest['uploads']} uploads, found {found}")
    return manifest


# --------------------------------------------------------------------------
# R2 (S3 API, AWS Signature Version 4)
# --------------------------------------------------------------------------

EMPTY_SHA = hashlib.sha256(b"").hexdigest()


def _hmac(key, text):
    return hmac.new(key, text.encode(), hashlib.sha256).digest()


def sign(method, host, path, query, headers, payload_sha, key_id, secret, at, region="auto"):
    """Headers (incl. Authorization) for one request. path must already be URL-encoded."""
    stamp, day = at.strftime("%Y%m%dT%H%M%SZ"), at.strftime("%Y%m%d")
    signed = {"host": host, "x-amz-content-sha256": payload_sha, "x-amz-date": stamp}
    signed.update({k.lower(): v.strip() for k, v in headers.items()})
    names = ";".join(sorted(signed))
    canonical_headers = "".join(f"{k}:{signed[k]}\n" for k in sorted(signed))
    request = "\n".join([method, path, canonical_query(query), canonical_headers, names, payload_sha])
    scope = f"{day}/{region}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(request.encode()).hexdigest()])
    key = _hmac(_hmac(_hmac(_hmac(b"AWS4" + secret.encode(), day), region), "s3"), "aws4_request")
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    del signed["host"]                              # requests sets it
    signed["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={key_id}/{scope}, SignedHeaders={names}, "
                               f"Signature={signature}")
    return signed


def canonical_query(query):
    return "&".join(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in sorted(query.items()))


def _request(cfg, method, key="", query=None, body=None, payload_sha=EMPTY_SHA, stream=False):
    path = "/" + quote(f"{cfg.bucket}/{key}" if key else cfg.bucket, safe="/-_.~")
    query = query or {}
    headers = sign(method, urlsplit(cfg.endpoint).netloc, path, query, {}, payload_sha, cfg.key_id, cfg.secret,
                   datetime.now(timezone.utc))
    url = cfg.endpoint + path + ("?" + canonical_query(query) if query else "")
    try:
        r = requests.request(method, url, headers=headers, data=body, timeout=TIMEOUT, stream=stream,
                             allow_redirects=False)
    except requests.RequestException as e:
        raise BackupError(f"Couldn't reach R2 ({type(e).__name__})") from e
    if r.status_code != 200:
        code = re.search(r"<Code>(\w+)</Code>", "" if method == "HEAD" else r.text[:2000])
        r.close()
        raise BackupError(f"R2 refused the request: {code[1] if code else 'HTTP'} ({r.status_code})")
    return r


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def upload(cfg, path, key):
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        _request(cfg, "PUT", key, body=f, payload_sha=_sha256(path)).close()
    stored = int(_request(cfg, "HEAD", key).headers.get("Content-Length", -1))
    if stored != size:
        raise BackupError(f"R2 stored {stored} bytes instead of {size}")


def list_backups(cfg):
    """[(key, bytes)] oldest first."""
    found, query = [], {"list-type": "2", "prefix": PREFIX}
    while True:
        root = ET.fromstring(_request(cfg, "GET", query=query).content)
        ns = root.tag[:root.tag.index("}") + 1] if root.tag.startswith("{") else ""
        found += [(c.findtext(f"{ns}Key"), int(c.findtext(f"{ns}Size"))) for c in root.iter(f"{ns}Contents")]
        token = root.findtext(f"{ns}NextContinuationToken")
        if root.findtext(f"{ns}IsTruncated") != "true" or not token:
            return sorted(found)
        query["continuation-token"] = token


def download(cfg, key, dst):
    r = _request(cfg, "GET", key, stream=True)
    with r, open(dst, "wb") as f:
        for chunk in r.iter_content(CHUNK):
            f.write(chunk)


# --------------------------------------------------------------------------
# One backup
# --------------------------------------------------------------------------

def run(cfg, data_dir, version="dev", at=None):
    """Copy, archive, encrypt, test-restore, upload, confirm. Returns {"key", "size", "rows"}."""
    at = at or datetime.now(timezone.utc)
    key = f"{PREFIX}invoices-{at.strftime('%Y%m%dT%H%M%SZ')}.fwbk"
    with tempfile.TemporaryDirectory() as work:
        archive, manifest = make_archive(data_dir, work, at.strftime("%Y-%m-%d %H:%M:%S"), version)
        enc = os.path.join(work, "backup.fwbk")
        encrypt(archive, enc, cfg.passphrase)
        trial = os.path.join(work, "trial")
        if restore(enc, trial, cfg.passphrase) != manifest:
            raise BackupError("The test restore didn't match the backup")
        shutil.rmtree(trial)
        upload(cfg, enc, key)
        return {"key": key, "size": os.path.getsize(enc), "rows": manifest["rows"]}


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

def _need_config():
    cfg, problem = config_from(os.environ)
    if not cfg:
        raise BackupError(problem or "Backups aren't set up: the BACKUP_... variables are empty")
    return cfg


def _passphrase():
    import getpass
    return os.environ.get("BACKUP_PASSPHRASE", "").strip() or getpass.getpass("Backup passphrase: ").strip()


def main(argv):
    try:
        if argv[:1] == ["list"] and len(argv) == 1:
            for key, size in list_backups(_need_config()):
                print(f"{size:>12,}  {key}")
        elif argv[:1] == ["copy"] and len(argv) == 2:
            copy_db(os.path.join(os.environ.get("DATA_DIR", "/data"), "invoices.db"), argv[1])
            print(f"Copied to {argv[1]}: {check_db(argv[1])}")
        elif argv[:1] == ["restore"] and len(argv) == 3:
            what, dest = argv[1:]
            with tempfile.TemporaryDirectory() as work:
                path = what
                if not os.path.isfile(what):
                    cfg = _need_config()
                    if what == "latest":
                        have = list_backups(cfg)
                        if not have:
                            raise BackupError("The bucket has no backups")
                        what = have[-1][0]
                    path = os.path.join(work, "backup.fwbk")
                    download(cfg, what, path)
                manifest = restore(path, dest, _passphrase())
            print(f"Restored {what} to {dest}\nMade {manifest['made_at']} UTC by version {manifest['app_version']}: "
                  f"{manifest['rows']}, {manifest['uploads']} upload(s). Live data was not changed.")
        else:
            print(__doc__)
            return 2
    except BackupError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
