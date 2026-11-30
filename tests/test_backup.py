"""Tests for app/backup.py (nightly encrypted backups), against a fake R2 on localhost.

Run: python -I -m unittest discover -s tests -p "test_backup.py"
"""
import contextlib
import hashlib
import io
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import backup as K  # noqa: E402

TORONTO = ZoneInfo("America/Toronto")
PASS = "correct horse battery staple"
AT = datetime(2026, 12, 1, 8, 0, 12, tzinfo=timezone.utc)
KEY = "nightly/invoices-20261201T080012Z.fwbk"


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


def toronto(*a):
    return datetime(*a, tzinfo=TORONTO)


class FakeR2(BaseHTTPRequestHandler):
    """Stores objects in memory. Checks the body against x-amz-content-sha256, like R2 does."""
    objects, fail, short = {}, None, False

    def log_message(self, *a):
        pass

    def reply(self, code, body=b"", length=None):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body) if length is None else length))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def handle_any(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if FakeR2.fail:
            return self.reply(403, f"<Error><Code>{FakeR2.fail}</Code></Error>".encode())
        if not self.headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=kid/") \
                or hashlib.sha256(body).hexdigest() != self.headers["x-amz-content-sha256"]:
            return self.reply(403, b"<Error><Code>SignatureDoesNotMatch</Code></Error>")
        url = urlsplit(self.path)
        key = unquote(url.path).removeprefix("/bkt").removeprefix("/")
        if not key:
            return self.list_page(parse_qs(url.query))
        if self.command == "PUT":
            FakeR2.objects[key] = body
            return self.reply(200)
        if key not in FakeR2.objects:
            return self.reply(404, b"<Error><Code>NoSuchKey</Code></Error>")
        data = FakeR2.objects[key]
        self.reply(200, data, len(data) - 1 if FakeR2.short and self.command == "HEAD" else None)

    def list_page(self, query):
        """Two per page, so paging is exercised."""
        keys = sorted(k for k in FakeR2.objects if k.startswith(query["prefix"][0]))
        start = int(query.get("continuation-token", ["0"])[0])
        rows = "".join(f"<Contents><Key>{k}</Key><Size>{len(FakeR2.objects[k])}</Size></Contents>"
                       for k in keys[start:start + 2])
        more = start + 2 < len(keys)
        tail = f"<NextContinuationToken>{start + 2}</NextContinuationToken>" if more else ""
        self.reply(200, ('<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                         f"<IsTruncated>{str(more).lower()}</IsTruncated>{rows}{tail}</ListBucketResult>").encode())

    do_GET = do_PUT = do_HEAD = handle_any


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeR2)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeR2.objects, FakeR2.fail, FakeR2.short = {}, None, False
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.data = self.path("data")
        os.makedirs(os.path.join(self.data, "uploads"))
        with open(os.path.join(self.data, "uploads", "logo.png"), "wb") as f:
            f.write(b"\x89PNG logo")
        with open(os.path.join(self.data, "secret_key"), "w") as f:
            f.write("session-key")
        # kept open, like the running app: the rows stay in the -wal file
        self.con = sqlite3.connect(os.path.join(self.data, "invoices.db"))
        self.addCleanup(self.con.close)
        self.con.executescript("PRAGMA journal_mode=WAL; PRAGMA wal_autocheckpoint=0;"
                               "CREATE TABLE invoices(id INTEGER PRIMARY KEY, number TEXT);"
                               "CREATE TABLE payments(id INTEGER PRIMARY KEY); CREATE TABLE clients(id INTEGER PRIMARY KEY);")
        self.con.execute("INSERT INTO invoices(number) VALUES('FW-1001')")
        self.con.commit()
        self.cfg = K.Config(f"http://127.0.0.1:{self.server.server_address[1]}", "bkt", "kid", "shh", PASS)

    def path(self, *names):
        return os.path.join(self.tmp, *names)

    def stored(self):
        path = self.path("stored.fwbk")
        with open(path, "wb") as f:
            f.write(FakeR2.objects[KEY])
        return path


class RoundTrip(Case):
    def test_backup_then_restore(self):
        done = K.run(self.cfg, self.data, "abc1234", AT)
        self.assertEqual(done, {"key": KEY, "size": len(FakeR2.objects[KEY]),
                                "rows": {"invoices": 1, "payments": 0, "clients": 0}})
        out = self.path("out")
        manifest = K.restore(self.stored(), out, PASS)
        self.assertEqual((manifest["made_at"], manifest["app_version"]), ("2026-12-01 08:00:12", "abc1234"))
        con = sqlite3.connect(os.path.join(out, "invoices.db"))
        self.assertEqual(con.execute("SELECT number FROM invoices").fetchall(), [("FW-1001",)])
        con.close()
        with open(os.path.join(out, "uploads", "logo.png"), "rb") as f:
            self.assertEqual(f.read(), b"\x89PNG logo")
        self.assertEqual(sorted(os.listdir(out)), ["invoices.db", "manifest.json", "uploads"])   # no secret_key

    def test_nothing_readable_leaves_the_nas(self):
        K.run(self.cfg, self.data, at=AT)
        for text in (b"SQLite format", b"FW-1001", b"PNG", b"manifest", b"session-key", PASS.encode()):
            self.assertNotIn(text, FakeR2.objects[KEY])

    def test_same_data_encrypts_differently_each_time(self):
        K.run(self.cfg, self.data, at=AT)
        first = FakeR2.objects[KEY]
        K.run(self.cfg, self.data, at=AT)
        self.assertNotEqual(first[:K.HEADER], FakeR2.objects[KEY][:K.HEADER])

    def test_live_data_is_untouched(self):
        K.run(self.cfg, self.data, at=AT)
        self.con.execute("INSERT INTO invoices(number) VALUES('FW-1002')")
        self.con.commit()
        self.assertEqual(self.con.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_backup_while_a_write_is_open(self):
        self.con.execute("INSERT INTO invoices(number) VALUES('not committed')")
        self.assertEqual(K.run(self.cfg, self.data, at=AT)["rows"]["invoices"], 1)
        self.con.rollback()

    def test_many_chunks(self):
        with open(os.path.join(self.data, "uploads", "big.bin"), "wb") as f:
            f.write(os.urandom(3 * K.CHUNK + 17))
        K.run(self.cfg, self.data, at=AT)
        self.assertEqual(K.restore(self.stored(), self.path("out"), PASS)["uploads"], 2)


class Copy(Case):
    def test_includes_rows_a_plain_file_copy_misses(self):
        src = os.path.join(self.data, "invoices.db")
        with open(src, "rb") as i, open(self.path("plain.db"), "wb") as o:
            o.write(i.read())
        with self.assertRaises(K.BackupError):
            K.check_db(self.path("plain.db"))           # the old README command's result
        K.copy_db(src, self.path("safe.db"))
        self.assertEqual(K.check_db(self.path("safe.db"))["invoices"], 1)
        self.assertFalse(os.path.exists(self.path("safe.db-wal")))

    def test_never_overwrites_or_invents_a_database(self):
        with self.assertRaisesRegex(K.BackupError, "already exists"):
            K.copy_db(os.path.join(self.data, "invoices.db"), os.path.join(self.data, "secret_key"))
        with self.assertRaisesRegex(K.BackupError, "No database"):
            K.copy_db(self.path("nope.db"), self.path("x.db"))
        self.assertFalse(os.path.exists(self.path("nope.db")))


class Refusals(Case):
    def restore_fails(self, data, message, passphrase=PASS):
        path = self.path("bad.fwbk")
        with open(path, "wb") as f:
            f.write(data)
        with self.assertRaisesRegex(K.BackupError, message):
            K.restore(path, self.path("out"), passphrase)
        self.assertFalse(os.path.exists(self.path("out")))

    def test_wrong_passphrase_or_damage(self):
        K.run(self.cfg, self.data, at=AT)
        good = FakeR2.objects[KEY]
        self.restore_fails(good, "Wrong passphrase", "another passphrase, also long")
        for at in (len(K.MAGIC), K.HEADER + 5, len(good) - 1):      # salt, data, tag
            self.restore_fails(good[:at] + bytes([good[at] ^ 1]) + good[at + 1:], "damaged")
        self.restore_fails(good[:-40], "damaged")
        self.restore_fails(b"hello", "not an invoices backup")
        self.restore_fails(b"PK" + good[2:], "not an invoices backup")

    def test_restore_never_overwrites(self):
        K.run(self.cfg, self.data, at=AT)
        with self.assertRaisesRegex(K.BackupError, "isn't empty"):
            K.restore(self.stored(), self.data, PASS)

    def test_incomplete_backup_is_noticed(self):
        real = K.make_archive
        for change, message in (({"rows": {"invoices": 2, "payments": 0, "clients": 0}}, "expected .* found"),
                                ({"uploads": 5}, "expected 5 uploads, found 1")):
            def wrong(*args, change=change):
                with mock.patch.object(K.json, "dump", lambda m, f, indent: f.write(K.json.dumps(dict(m, **change)))):
                    return real(*args)
            with mock.patch.object(K, "make_archive", wrong):
                with self.assertRaisesRegex(K.BackupError, message):
                    K.run(self.cfg, self.data, at=AT)
        self.assertEqual(FakeR2.objects, {})

    def test_decrypt_leaves_nothing_behind_on_failure(self):
        K.run(self.cfg, self.data, at=AT)
        with self.assertRaises(K.BackupError):
            K.decrypt(self.stored(), self.path("plain"), "another passphrase, also long")
        self.assertFalse(os.path.exists(self.path("plain")))

    def test_damaged_database_is_not_uploaded(self):
        self.con.close()
        with open(os.path.join(self.data, "invoices.db"), "r+b") as f:
            f.seek(0)
            f.write(b"garbage" * 600)
        with self.assertRaises((K.BackupError, sqlite3.Error)):
            K.run(self.cfg, self.data, at=AT)
        self.assertEqual(FakeR2.objects, {})

    def test_failed_test_restore_is_not_uploaded(self):
        with mock.patch.object(K, "restore", side_effect=K.BackupError("no good")):
            with self.assertRaisesRegex(K.BackupError, "no good"):
                K.run(self.cfg, self.data, at=AT)
        self.assertEqual(FakeR2.objects, {})

    def test_r2_problems(self):
        FakeR2.fail = "AccessDenied"
        with self.assertRaisesRegex(K.BackupError, r"AccessDenied \(403\)"):
            K.run(self.cfg, self.data, at=AT)
        FakeR2.fail, FakeR2.short = None, True
        with self.assertRaisesRegex(K.BackupError, "R2 stored"):
            K.run(self.cfg, self.data, at=AT)
        with self.assertRaisesRegex(K.BackupError, "Couldn't reach R2") as e:
            K.run(self.cfg._replace(endpoint="http://127.0.0.1:1"), self.data, at=AT)
        self.assertNotIn("shh", str(e.exception))


class CommandLine(Case):
    def main(self, *args, **env):
        base = {"DATA_DIR": self.data, "BACKUP_R2_ENDPOINT": self.cfg.endpoint, "BACKUP_R2_BUCKET": "bkt",
                "BACKUP_R2_ACCESS_KEY_ID": "kid", "BACKUP_R2_SECRET_ACCESS_KEY": "shh", "BACKUP_PASSPHRASE": PASS}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, dict(base, **env)), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = K.main(list(args))
        return code, out.getvalue() + err.getvalue()

    def test_list_restore_copy(self):
        for day in (1, 2, 3):
            K.run(self.cfg, self.data, at=AT + timedelta(days=day))
        FakeR2.objects["other/thing"] = b"x"
        self.assertEqual([k for k, _s in K.list_backups(self.cfg)],
                         [f"nightly/invoices-2026120{d}T080012Z.fwbk" for d in (2, 3, 4)])
        self.assertIn("20261204T080012Z", self.main("list")[1])
        code, text = self.main("restore", "latest", self.path("out"))
        self.assertEqual(code, 0, text)
        self.assertIn("20261204T080012Z", text)
        self.assertTrue(os.path.exists(self.path("out", "invoices.db")))
        self.assertEqual(self.main("copy", self.path("c.db"))[0], 0)

    def test_restore_a_downloaded_file_without_r2(self):
        K.run(self.cfg, self.data, at=AT)
        code, text = self.main("restore", self.stored(), self.path("out"), BACKUP_R2_ENDPOINT="")
        self.assertEqual(code, 0, text)

    def test_problems_are_plain_messages(self):
        self.assertEqual(self.main(), (2, K.__doc__ + "\n"))
        code, text = self.main("restore", "latest", self.path("out"))
        self.assertEqual((code, text), (1, "Error: The bucket has no backups\n"))
        code, text = self.main("restore", "nightly/nope.fwbk", self.path("out"))
        self.assertEqual((code, text), (1, "Error: R2 refused the request: NoSuchKey (404)\n"))


class Signing(unittest.TestCase):
    """The worked examples in AWS's Signature Version 4 documentation."""
    AT = utc(2013, 5, 24)

    def sig(self, method, path, query=None, headers=None, sha=K.EMPTY_SHA):
        h = K.sign(method, "examplebucket.s3.amazonaws.com", path, query or {}, headers or {}, sha,
                   "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", self.AT, "us-east-1")
        return h["Authorization"].rsplit("=", 1)[1]

    def test_get_object(self):
        self.assertEqual(self.sig("GET", "/test.txt", headers={"Range": "bytes=0-9"}),
                         "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41")

    def test_put_object(self):
        sha = hashlib.sha256(b"Welcome to Amazon S3.").hexdigest()
        self.assertEqual(self.sig("PUT", "/test%24file.text", sha=sha,
                                  headers={"Date": "Fri, 24 May 2013 00:00:00 GMT",
                                           "x-amz-storage-class": "REDUCED_REDUNDANCY"}),
                         "98ad721746da40c64f1a55b78f14c238d841ea1380cd77a1b5971af0ece108bd")

    def test_list_objects(self):
        self.assertEqual(self.sig("GET", "/", {"max-keys": "2", "prefix": "J"}),
                         "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7")

    def test_query_is_sorted_and_encoded(self):
        self.assertEqual(K.canonical_query({"list-type": "2", "prefix": "nightly/", "continuation-token": "a+b/c="}),
                         "continuation-token=a%2Bb%2Fc%3D&list-type=2&prefix=nightly%2F")


class Schedule(unittest.TestCase):
    def test_slot_is_three_in_the_studio(self):
        self.assertEqual(K.last_slot(toronto(2026, 12, 1, 2, 59)), utc(2026, 11, 30, 8))
        self.assertEqual(K.last_slot(toronto(2026, 12, 1, 3, 0)), utc(2026, 12, 1, 8))

    def test_slot_around_clock_changes(self):
        self.assertEqual(K.last_slot(toronto(2026, 3, 8, 4)), utc(2026, 3, 8, 7))       # EDT starts
        self.assertEqual(K.last_slot(toronto(2026, 11, 1, 4)), utc(2026, 11, 1, 8))     # EST starts
        self.assertEqual(K.last_slot(toronto(2026, 11, 1, 2)), utc(2026, 10, 31, 7))

    def test_due_once_a_night(self):
        now = toronto(2026, 12, 1, 3, 5)
        self.assertTrue(K.is_due(now, utc(2026, 11, 30, 8, 4), utc(2026, 11, 30, 8, 4)))
        self.assertFalse(K.is_due(now, utc(2026, 12, 1, 8, 1), utc(2026, 12, 1, 8, 1)))
        self.assertFalse(K.is_due(toronto(2026, 12, 2, 2, 59), utc(2026, 12, 1, 8, 1), utc(2026, 12, 1, 8, 1)))

    def test_first_backup_and_missed_nights_run_right_away(self):
        now = toronto(2026, 12, 1, 14, 0)
        self.assertTrue(K.is_due(now, None, None))
        self.assertTrue(K.is_due(now, utc(2026, 11, 20, 8), utc(2026, 11, 20, 8)))

    def test_failed_try_waits_an_hour(self):
        ok, tried = utc(2026, 11, 30, 8), utc(2026, 12, 1, 8, 0)
        self.assertFalse(K.is_due(toronto(2026, 12, 1, 3, 50), ok, tried))
        self.assertTrue(K.is_due(toronto(2026, 12, 1, 4, 0), ok, tried))
        self.assertFalse(K.is_due(toronto(2026, 12, 1, 3, 50), None, tried))

    def test_wrong_clock_cannot_switch_backups_off(self):
        now = toronto(2026, 12, 1, 12, 0)
        self.assertTrue(K.is_due(now, utc(2031, 1, 1), utc(2031, 1, 1)))
        self.assertTrue(K.is_stale(now, utc(2031, 1, 1)))
        self.assertTrue(K.should_alert(now, utc(2031, 1, 1), utc(2031, 1, 1)))

    def test_stale_and_alerts(self):
        now = toronto(2026, 12, 1, 12, 0)
        self.assertTrue(K.is_stale(now, None))
        self.assertFalse(K.is_stale(now, now - timedelta(hours=35)))
        self.assertTrue(K.is_stale(now, now - timedelta(hours=37)))
        self.assertTrue(K.should_alert(now, None, None))
        self.assertFalse(K.should_alert(now, now - timedelta(hours=25), None))
        self.assertTrue(K.should_alert(now, now - timedelta(hours=27), None))
        self.assertFalse(K.should_alert(now, now - timedelta(hours=27), now - timedelta(hours=23)))
        self.assertTrue(K.should_alert(now, now - timedelta(hours=50), now - timedelta(hours=24)))


class Settings(unittest.TestCase):
    GOOD = {"BACKUP_R2_ENDPOINT": "https://abc.r2.cloudflarestorage.com/", "BACKUP_R2_BUCKET": "flamewise-backups",
            "BACKUP_R2_ACCESS_KEY_ID": "k", "BACKUP_R2_SECRET_ACCESS_KEY": "s", "BACKUP_PASSPHRASE": PASS}

    def problem(self, **change):
        cfg, problem = K.config_from(dict(self.GOOD, **change))
        self.assertIsNone(cfg)
        return problem

    def test_ready(self):
        cfg, problem = K.config_from(self.GOOD)
        self.assertEqual((cfg.endpoint, problem), ("https://abc.r2.cloudflarestorage.com", ""))

    def test_not_set_up(self):
        self.assertEqual(K.config_from({}), (None, ""))
        self.assertEqual(K.config_from({k: "" for k in self.GOOD}), (None, ""))

    def test_set_up_wrong(self):
        self.assertIn("BACKUP_PASSPHRASE", self.problem(BACKUP_PASSPHRASE=" "))
        self.assertIn("at least", self.problem(BACKUP_PASSPHRASE="short"))
        for bad in ("http://abc.r2.cloudflarestorage.com", "abc.r2.cloudflarestorage.com",
                    "https://abc.r2.cloudflarestorage.com/bucket"):
            self.assertIn("ENDPOINT", self.problem(BACKUP_R2_ENDPOINT=bad))
        self.assertIn("BUCKET", self.problem(BACKUP_R2_BUCKET="https://x/y"))


if __name__ == "__main__":
    unittest.main()
