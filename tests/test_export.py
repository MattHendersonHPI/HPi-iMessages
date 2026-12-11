"""Tests against a synthetic backup. No real iPhone backup is opened."""

from __future__ import annotations

import csv
import hashlib
import plistlib
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image

from reportlab.platypus import Paragraph

from imessage_export.attributed import decode_attributed_body, message_text
from imessage_export.backup import backups_from_choice, file_id_for, open_backup, read_backup_info, sha256_file
from imessage_export.errors import ExportError
from imessage_export.exporter import conversations_for, export_conversation
from imessage_export.messages import AttachmentRef, MessageRecord, _build_record, _edit_history
from imessage_export.report import _bubble, _chunks, _register_fonts, _styles, build_pdf
from imessage_export.timeutil import apple_to_utc, format_eastern, parse_date_range

PASSWORD = "super-secret-backup-password"
JPEG_BYTES = None  # filled in setUpModule


def setUpModule():
    global JPEG_BYTES
    folder = Path(tempfile.mkdtemp(prefix="hpi_jpeg_"))
    path = folder / "pixel.jpg"
    Image.new("RGB", (16, 16), (180, 30, 30)).save(path, format="JPEG")
    JPEG_BYTES = path.read_bytes()
    shutil.rmtree(folder)


def apple_nano(moment: datetime) -> int:
    return int(round((moment.timestamp() - 978307200) * 1_000_000_000))


def typedstream_string(text: str) -> bytes:
    raw = text.encode("utf-8")
    if len(raw) > 127:
        raise ValueError("test helper only covers short strings")
    return b"NSString" + bytes([0x01, 0x94, 0x84, 0x01, 0x2B, len(raw)]) + raw


def eastern(year, month, day, hour, minute=0):
    from zoneinfo import ZoneInfo

    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo("America/New_York"))


class FormatTests(unittest.TestCase):
    def test_published_backup_file_ids(self):
        self.assertEqual(
            file_id_for("HomeDomain", "Library/SMS/sms.db"),
            "3d0d7e5fb2ce288813306e4d4636395e047a3d28",
        )
        self.assertEqual(
            file_id_for("HomeDomain", "Library/SMS/sms.db-wal"),
            "cd47480f213dba9bc38ee792775d17e3f5a73a59",
        )
        self.assertEqual(
            file_id_for("HomeDomain", "Library/AddressBook/AddressBook.sqlitedb"),
            "31bb7ba8914766d4ba40d6dfb6113c8b614be442",
        )

    def test_apple_time_units_and_eastern_offset(self):
        self.assertEqual(int(apple_to_utc(707521234000000000).timestamp()), 1685828434)
        self.assertEqual(int(apple_to_utc(707521234).timestamp()), 1685828434)
        self.assertIsNone(apple_to_utc(0))
        self.assertIsNone(apple_to_utc(None))
        winter = format_eastern(apple_to_utc(apple_nano(datetime(2026, 1, 15, 17, 0, tzinfo=timezone.utc))))
        summer = format_eastern(apple_to_utc(apple_nano(datetime(2026, 7, 15, 16, 0, tzinfo=timezone.utc))))
        self.assertTrue(winter.startswith("2026-01-15T12:00:00"), winter)
        self.assertTrue(winter.endswith("-05:00"), winter)
        self.assertTrue(summer.startswith("2026-07-15T12:00:00"), summer)
        self.assertTrue(summer.endswith("-04:00"), summer)

    def test_date_range_is_inclusive_in_eastern_time(self):
        start, end = parse_date_range("2026-07-01", "2026-07-31")
        self.assertEqual(start, eastern(2026, 7, 1, 0, 0))
        self.assertEqual(end, eastern(2026, 8, 1, 0, 0))
        with self.assertRaises(ValueError):
            parse_date_range("2026-08-02", "2026-08-01")
        with self.assertRaises(ValueError):
            parse_date_range("07/01/2026", "")

    def test_attributed_body_skips_class_names_and_strips_attachment_marker(self):
        blob = typedstream_string("NSMutableAttributedString") + typedstream_string("Hello from attributed")
        self.assertEqual(decode_attributed_body(blob), "Hello from attributed")
        self.assertEqual(message_text(None, blob), ("Hello from attributed", "attributedBody"))
        self.assertEqual(message_text("Caption\ufffc", None), ("Caption", "text column"))
        self.assertEqual(message_text("\ufffc", None), ("", "none"))
        fallback = decode_attributed_body(b"\x00\x01Hello fallback text\x00short")
        self.assertEqual(fallback, "Hello fallback text")


class BackupExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="hpi_backup_")
        self.root = Path(self.temp.name)
        self.backup = self.root / "Backup" / ("ab" * 20)
        self.backup.mkdir(parents=True)
        self.jpeg = self.root / "photo.jpg"
        self.jpeg.write_bytes(JPEG_BYTES)
        _build_backup(self)

    def tearDown(self):
        self.temp.cleanup()

    def test_lists_contacts_and_exports_the_thread(self):
        before = _snapshot(self.backup)
        info = read_backup_info(self.backup)
        self.assertFalse(info.encrypted)
        self.assertEqual(info.device_name, "Case iPhone")
        self.assertIn("iPhone 15 Pro Max", info.model_label)
        session = open_backup(info, PASSWORD)
        try:
            listed = {item.label: item for item in conversations_for(session)}
            self.assertIn("Alex Rivera", listed)
            self.assertIn("Sam Lee", listed)
            self.assertIn("Ops team", listed)
            self.assertIn("Alex Rivera, Sam Lee", listed["Ops team"].participants)
            self.assertTrue(listed["Ops team"].is_group)
            self.assertEqual(listed["empty-chat"].message_count, 0)

            output = self.root / "out"
            result = export_conversation(session, listed["Alex Rivera"], "", "", output)
            rows = _csv_by_guid(result.folder / "messages.csv")
            self.assertEqual(len(rows), 13)
            self.assertEqual(rows["m1"]["sender"], "Alex Rivera")
            # A leading + is prefixed so Excel keeps the number as text.
            self.assertEqual(rows["m1"]["sender_address"], "'+15557654321")
            self.assertIn("Read on this iPhone", rows["m1"]["read_status"])
            self.assertEqual(rows["m2"]["sender"], "Me")
            self.assertEqual(rows["m2"]["sender_address"], "'+15551230000")
            self.assertEqual(rows["m2"]["delivery_status"], "Delivered")
            self.assertIn("No read receipt", rows["m2"]["read_status"])
            self.assertNotIn("Unread", rows["m2"]["read_status"])
            self.assertEqual(rows["m3"]["text"], "Hello from attributed")
            self.assertEqual(rows["m3"]["text_source"], "attributedBody")
            self.assertTrue(rows["m3"]["attachment_files"])
            self.assertTrue(rows["m3"]["timestamp_eastern"].startswith("2026-07-15T12:00:00"))
            self.assertTrue(rows["m3"]["timestamp_eastern"].endswith("-04:00"))
            self.assertEqual(rows["m5"]["kind"], "reaction")
            self.assertIn("Liked a message", rows["m5"]["text"])
            self.assertIn("Hello from attributed", rows["m5"]["text"])
            self.assertEqual(rows["m5"]["earlier_text"], "")
            self.assertEqual(rows["m5"]["edited"], "no")
            self.assertEqual(rows["m1"]["edited"], "no")
            self.assertEqual(rows["m1"]["earlier_text"], "")
            self.assertEqual(rows["m6"]["edited"], "yes")
            self.assertEqual(rows["m6"]["earlier_text"], "old wording")
            self.assertNotIn("earlier wording", rows["m6"]["parse_notes"])
            for row in rows.values():
                self.assertNotIn("AppleSMSSpamFilter", row["earlier_text"])
                self.assertNotIn("TrustKitPublicKeyPin", row["earlier_text"])
                self.assertNotIn("tapback-associated-summary", row["earlier_text"])
                self.assertNotIn("reaction-edit-should-be-ignored", row["earlier_text"])
            self.assertEqual(rows["m7"]["text"], "Newest wal message")
            self.assertTrue(rows["m8"]["delivery_status"].startswith("Failed (error 22)"))
            self.assertIn("Unread on this iPhone", rows["m9"]["read_status"])
            self.assertEqual(rows["m9"]["subject"], "Meet")
            self.assertEqual(rows["m9"]["service"], "SMS")
            self.assertEqual(rows["m10"]["text"], "")
            self.assertNotIn("\ufffc", rows["m10"]["text"])
            self.assertIn("MISSING", rows["m4"]["attachment_notes"])
            self.assertTrue(rows["m11"]["text"].startswith("'=cmd"))

            copied = list((result.folder / "attachments").glob("*photo.jpg"))
            self.assertGreaterEqual(len(copied), 1)
            for copy in copied:
                self.assertEqual(sha256_file(copy), hashlib.sha256(JPEG_BYTES).hexdigest())
                self.assertTrue(copy.name.startswith("2026-"))
            self.assertFalse(any("missing" in path.name for path in (result.folder / "attachments").iterdir()))

            pdf = (result.folder / "conversation.pdf").read_bytes()
            self.assertTrue(pdf.startswith(b"%PDF"))
            self.assertTrue(b"/Subtype /Image" in pdf or b"DCTDecode" in pdf)
            pdf_text = _pdf_text(pdf)
            self.assertEqual(pdf_text.count("Earlier text"), 1)
            self.assertIn("Earlier text: old wording", pdf_text)
            self.assertNotIn("AppleSMSSpamFilter", pdf_text)
            self.assertNotIn("TrustKitPublicKeyPin", pdf_text)
            self.assertNotIn("reaction-edit-should-be-ignored", pdf_text)
            self.assertNotIn("tapback-associated-summary", pdf_text)

            _assert_hashes(result.folder)
            log = (result.folder / "export_log.txt").read_text(encoding="utf-8")
            self.assertIn("Case iPhone", log)
            self.assertIn("Alex Rivera", log)
            self.assertIn("Rows exported: 13", log)
            self.assertIn(PASSWORD, log) if False else self.assertNotIn(PASSWORD, log)
            self.assertIn("was not modified", log)
            self.assertIn("3d0d7e5fb2ce288813306e4d4636395e047a3d28", log)
            stored = sha256_file(self.backup / "3d" / "3d0d7e5fb2ce288813306e4d4636395e047a3d28")
            self.assertIn(stored, log)
            blob = b"".join(path.read_bytes() for path in result.folder.rglob("*") if path.is_file())
            self.assertNotIn(PASSWORD.encode(), blob)

            july = export_conversation(
                session, listed["Alex Rivera"], "2026-07-01", "2026-07-31", output
            )
            july_rows = _csv_by_guid(july.folder / "messages.csv")
            self.assertNotIn("m1", july_rows)
            self.assertNotIn("m2", july_rows)
            self.assertNotIn("m13", july_rows)
            self.assertIn("m3", july_rows)
            self.assertIn("m7", july_rows)
            self.assertIn("m12", july_rows)
            self.assertEqual(len(july_rows), 10)

            group = export_conversation(session, listed["Ops team"], "", "", output)
            group_rows = list(_csv_by_guid(group.folder / "messages.csv").values())
            senders = {row["text"]: row["sender"] for row in group_rows}
            self.assertEqual(senders["Group ping"], "Sam Lee")
            self.assertEqual(senders["Group reply"], "Me")

            with self.assertRaises(ExportError) as empty:
                export_conversation(session, listed["empty-chat"], "", "", output)
            self.assertIn("no messages", str(empty.exception).lower())

            with self.assertRaises(ExportError) as inside:
                export_conversation(session, listed["Sam Lee"], "", "", self.backup)
            self.assertIn("not inside the backup", str(inside.exception))
        finally:
            session.close()
        self.assertEqual(before, _snapshot(self.backup))

    def test_bad_dates_and_missing_folder(self):
        info = read_backup_info(self.backup)
        session = open_backup(info, "")
        try:
            listed = {item.label: item for item in conversations_for(session)}
            with self.assertRaises(ExportError) as caught:
                export_conversation(session, listed["Alex Rivera"], "2026-13-01", "", self.root / "out")
            self.assertIn("YYYY-MM-DD", str(caught.exception))
            with self.assertRaises(ExportError) as caught:
                export_conversation(session, listed["Alex Rivera"], "2020-01-01", "2020-01-02", self.root / "out")
            self.assertIn("dates you entered", str(caught.exception))
        finally:
            session.close()
        with self.assertRaises(ExportError):
            backups_from_choice(self.root / "does-not-exist")

    def test_encrypted_backup_requires_a_password_and_does_not_store_it(self):
        folder = self.root / "encrypted"
        folder.mkdir()
        _write_plist(folder / "Manifest.plist", {"IsEncrypted": True, "Version": "10.0"})
        _write_plist(folder / "Info.plist", {"Device Name": "Locked iPhone", "Product Type": "iPhone16,2"})
        info = read_backup_info(folder)
        self.assertTrue(info.encrypted)
        with self.assertRaises(ExportError) as missing:
            open_backup(info, "")
        self.assertIn("backup password", str(missing.exception).lower())
        before = _snapshot(folder)
        with self.assertRaises(ExportError) as rejected:
            open_backup(info, PASSWORD)
        self.assertNotIn(PASSWORD, str(rejected.exception))
        self.assertEqual(before, _snapshot(folder))

    def test_window_builds(self):
        try:
            import tkinter as tk
            from imessage_export.gui import ExporterApp
        except Exception as exc:
            self.skipTest(f"Tk is not available: {exc}")
        root = tk.Tk()
        root.withdraw()
        try:
            app = ExporterApp(root)
            self.assertIsNotNone(app.export_button)
        finally:
            root.destroy()


def _snapshot(folder: Path) -> dict:
    found = {}
    for path in folder.rglob("*"):
        if path.is_file():
            stat = path.stat()
            found[path.relative_to(folder).as_posix()] = (stat.st_size, stat.st_mtime_ns)
    return found


def _csv_by_guid(path: Path) -> dict[str, dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return {row["message_guid"]: row for row in csv.DictReader(handle)}


def _assert_hashes(folder: Path) -> None:
    sums = (folder / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines()
    self_names = {"SHA256SUMS.txt", "export_log.txt", "export_log.sha256"}
    hashed = set()
    for line in sums:
        digest, name = line.split("  ", 1)
        hashed.add(name)
        file_path = folder.joinpath(*name.split("/"))
        actual = hashlib.sha256(file_path.read_bytes()).hexdigest()
        if actual != digest:
            raise AssertionError(f"{name} hash is {actual}, sums file says {digest}")
    evidence = {
        path.relative_to(folder).as_posix()
        for path in folder.rglob("*")
        if path.is_file() and path.name not in self_names
    }
    if evidence != hashed:
        raise AssertionError(f"Hashed files {sorted(hashed)} do not match {sorted(evidence)}")
    log_hash, log_name = (folder / "export_log.sha256").read_text(encoding="utf-8").strip().split("  ", 1)
    if log_name != "export_log.txt":
        raise AssertionError(log_name)
    actual_log = hashlib.sha256((folder / "export_log.txt").read_bytes()).hexdigest()
    if actual_log != log_hash:
        raise AssertionError("export_log.sha256 does not match export_log.txt")
    if "export_log.txt" in hashed or "SHA256SUMS.txt" in hashed:
        raise AssertionError("The log or the sums file was included in its own list")


def _build_backup(self: BackupExportTests) -> None:
        sms_db, sms_wal = _message_database(self.root / "live" / "sms.db")
        address = _address_book(self.root / "live" / "AddressBook.sqlitedb")
        _write_plist(self.backup / "Info.plist", {
            "Device Name": "Case iPhone",
            "Product Type": "iPhone16,2",
            "Product Version": "18.5",
            "Phone Number": "+15551230000",
            "Serial Number": "TESTSERIAL",
            # Binary plists store this as a naive UTC timestamp.
            "Last Backup Date": datetime(2026, 7, 20, 18, 0),
        })
        _write_plist(self.backup / "Manifest.plist", {"IsEncrypted": False, "Version": "10.0"})
        _write_plist(self.backup / "Status.plist", {"SnapshotState": "finished"})
        manifest = sqlite3.connect(self.backup / "Manifest.db")
        manifest.execute(
            """
            CREATE TABLE Files (
                fileID TEXT PRIMARY KEY,
                domain TEXT,
                relativePath TEXT,
                flags INTEGER,
                file BLOB
            )
            """
        )
        photo_relative = "Library/SMS/Attachments/ab/cd/AAA/photo.jpg"
        _place(manifest, self.backup, "HomeDomain", "Library/SMS/sms.db", sms_db)
        _place(manifest, self.backup, "HomeDomain", "Library/SMS/sms.db-wal", sms_wal)
        _place(manifest, self.backup, "HomeDomain", "Library/AddressBook/AddressBook.sqlitedb", address)
        _place(manifest, self.backup, "MediaDomain", photo_relative, self.jpeg)
        manifest.commit()
        manifest.close()


def _place(manifest, backup: Path, domain: str, relative: str, source: Path) -> None:
    file_id = file_id_for(domain, relative)
    dest = backup / file_id[:2] / file_id
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, dest)
    manifest.execute(
        "INSERT INTO Files (fileID, domain, relativePath, flags, file) VALUES (?, ?, ?, 1, NULL)",
        (file_id, domain, relative),
    )


def _write_plist(path: Path, payload: dict) -> None:
    with path.open("wb") as handle:
        plistlib.dump(payload, handle, fmt=plistlib.FMT_BINARY)


def _message_database(path: Path) -> tuple[Path, Path]:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.executescript(
        """
        CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT, service TEXT);
        CREATE TABLE chat (
            ROWID INTEGER PRIMARY KEY,
            guid TEXT,
            chat_identifier TEXT,
            display_name TEXT,
            style INTEGER
        );
        CREATE TABLE message (
            ROWID INTEGER PRIMARY KEY,
            guid TEXT,
            text TEXT,
            attributedBody BLOB,
            handle_id INTEGER,
            is_from_me INTEGER,
            date INTEGER,
            date_read INTEGER,
            date_delivered INTEGER,
            date_edited INTEGER,
            date_retracted INTEGER,
            is_read INTEGER,
            is_sent INTEGER,
            is_delivered INTEGER,
            service TEXT,
            error INTEGER,
            cache_has_attachments INTEGER,
            associated_message_type INTEGER,
            associated_message_guid TEXT,
            associated_message_emoji TEXT,
            item_type INTEGER,
            subject TEXT,
            destination_caller_id TEXT,
            thread_originator_guid TEXT,
            message_summary_info BLOB
        );
        CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER);
        CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER);
        CREATE TABLE attachment (
            ROWID INTEGER PRIMARY KEY,
            guid TEXT,
            filename TEXT,
            mime_type TEXT,
            transfer_name TEXT,
            total_bytes INTEGER,
            uti TEXT
        );
        CREATE TABLE message_attachment_join (message_id INTEGER, attachment_id INTEGER);
        """
    )
    conn.execute("INSERT INTO handle VALUES (1, '+15557654321', 'iMessage')")
    conn.execute("INSERT INTO handle VALUES (2, 'sam@example.com', 'iMessage')")
    conn.execute("INSERT INTO chat VALUES (1, 'chat-alex', '+15557654321', '', 43)")
    conn.execute("INSERT INTO chat VALUES (2, 'chat-empty', 'empty-chat', '', 43)")
    conn.execute("INSERT INTO chat VALUES (3, 'chat-ops', 'ops-group', 'Ops team', 45)")
    conn.execute("INSERT INTO chat VALUES (4, 'chat-sam', 'sam@example.com', '', 43)")
    conn.execute("INSERT INTO chat_handle_join VALUES (1, 1)")
    conn.execute("INSERT INTO chat_handle_join VALUES (3, 1)")
    conn.execute("INSERT INTO chat_handle_join VALUES (3, 2)")
    conn.execute("INSERT INTO chat_handle_join VALUES (4, 2)")
    conn.execute(
        """
        INSERT INTO attachment VALUES (
            1, 'att-photo', '~/Library/SMS/Attachments/ab/cd/AAA/photo.jpg',
            'image/jpeg', 'photo.jpg', ?, 'public.jpeg'
        )
        """,
        (len(JPEG_BYTES),),
    )
    conn.execute(
        """
        INSERT INTO attachment VALUES (
            2, 'att-missing', '~/Library/SMS/Attachments/ff/ee/BBB/missing.jpg',
            'image/jpeg', 'missing.jpg', 100, 'public.jpeg'
        )
        """
    )
    jan = apple_nano(eastern(2026, 1, 15, 12, 0))
    jul = apple_nano(eastern(2026, 7, 15, 12, 0))
    jul_end = apple_nano(eastern(2026, 7, 31, 23, 30))
    august = apple_nano(eastern(2026, 8, 1, 0, 30))
    delivered = apple_nano(eastern(2026, 1, 15, 12, 1))
    read = apple_nano(eastern(2026, 1, 15, 12, 5))
    edited = apple_nano(eastern(2026, 7, 15, 13, 0))
    body = typedstream_string("NSMutableAttributedString") + typedstream_string("Hello from attributed")
    summary = plistlib.dumps(
        {
            "ec": {"0": [{"t": typedstream_string("old wording")}]},
            "spamFilteringMessageFlags": "AppleSMSSpamFilter/Junk",
            "trustkit": {"TSKConfiguration": "TrustKitPublicKeyPin"},
            "ams": "tapback-associated-summary",
        },
        fmt=plistlib.FMT_BINARY,
    )
    spam_only = plistlib.dumps(
        {
            "spamFilteringMessageFlags": "AppleSMSSpamFilter/Junk",
            "trustkit": b"xxxxTrustKitPublicKeyPinYYYY",
            "ams": "tapback-associated-summary",
        },
        fmt=plistlib.FMT_BINARY,
    )
    reaction_summary = plistlib.dumps(
        {
            "ec": {"0": [{"t": typedstream_string("reaction-edit-should-be-ignored")}]},
            "spamFilteringMessageFlags": "AppleSMSSpamFilter/Junk",
            "trustkit": "TrustKitPublicKeyPin",
            "ams": "tapback-associated-summary",
        },
        fmt=plistlib.FMT_BINARY,
    )
    rows = [
        _message(1, "m1", "See you then", None, 1, 0, jan, read, 0, 0, 1, 1, 1, "iMessage", 0, 0, 0, "", "", "", spam_only),
        _message(2, "m2", "Confirmed", None, 1, 1, jan + 1000000000, 0, delivered, 0, 0, 1, 1, "iMessage", 0, 0, 0, "", "", "+15551230000", ""),
        _message(3, "m3", None, body, 1, 0, jul, read, 0, 0, 1, 1, 1, "iMessage", 0, 1, 0, "", "", "", ""),
        _message(4, "m4", "Where is the file?", None, 1, 1, jul, 0, jul, 0, 0, 1, 1, "iMessage", 0, 1, 0, "", "", "+15551230000", ""),
        _message(5, "m5", None, None, 1, 0, jul + 2000000000, 0, 0, 0, 1, 1, 1, "iMessage", 0, 0, 2001, "p:0/m3", "", "", reaction_summary),
        _message(6, "m6", "final wording", None, 1, 1, jul + 3000000000, 0, jul, edited, 0, 1, 1, "iMessage", 0, 0, 0, "", "", "+15551230000", summary),
        _message(8, "m8", "did not send", None, 1, 1, jul, 0, 0, 0, 0, 0, 0, "iMessage", 22, 0, 0, "", "", "+15551230000", ""),
        _message(9, "m9", "Are you there", None, 1, 0, jul, 0, 0, 0, 0, 1, 1, "SMS", 0, 0, 0, "", "Meet", "", ""),
        _message(10, "m10", "\ufffc", None, 1, 0, jul, 0, 0, 0, 1, 1, 1, "iMessage", 0, 1, 0, "", "", "", ""),
        _message(11, "m11", "=cmd|'/c calc", None, 1, 1, jul, 0, jul, 0, 0, 1, 1, "iMessage", 0, 0, 0, "", "", "+15551230000", ""),
        _message(12, "m12", "end of window", None, 1, 0, jul_end, 0, 0, 0, 0, 1, 1, "iMessage", 0, 0, 0, "", "", "", ""),
        _message(13, "m13", "after window", None, 1, 0, august, 0, 0, 0, 0, 1, 1, "iMessage", 0, 0, 0, "", "", "", ""),
        _message(20, "g1", "Group ping", None, 2, 0, jul, 0, 0, 0, 1, 1, 1, "iMessage", 0, 0, 0, "", "", "", ""),
        _message(21, "g2", "Group reply", None, 2, 1, jul, 0, jul, 0, 0, 1, 1, "iMessage", 0, 0, 0, "", "", "+15551230000", ""),
        _message(30, "s1", "Email hello", None, 2, 0, jul, 0, 0, 0, 1, 1, 1, "iMessage", 0, 0, 0, "", "", "", ""),
    ]
    conn.executemany(
        """
        INSERT INTO message (
            ROWID, guid, text, attributedBody, handle_id, is_from_me, date, date_read,
            date_delivered, date_edited, date_retracted, is_read, is_sent, is_delivered,
            service, error, cache_has_attachments, associated_message_type,
            associated_message_guid, associated_message_emoji, item_type, subject,
            destination_caller_id, thread_originator_guid, message_summary_info
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
        """,
        rows,
    )
    for message_id, chat_id in (
        (1, 1), (2, 1), (3, 1), (4, 1), (5, 1), (6, 1), (8, 1), (9, 1),
        (10, 1), (11, 1), (12, 1), (13, 1), (20, 3), (21, 3), (30, 4),
    ):
        conn.execute("INSERT INTO chat_message_join VALUES (?, ?)", (chat_id, message_id))
    conn.execute("INSERT INTO message_attachment_join VALUES (3, 1)")
    conn.execute("INSERT INTO message_attachment_join VALUES (4, 2)")
    conn.execute("INSERT INTO message_attachment_join VALUES (10, 1)")
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.commit()
    # The next commit stays in the WAL. The main file keeps the earlier rows.
    wal_date = apple_nano(eastern(2026, 7, 16, 9, 0))
    conn.execute(
        """
        INSERT INTO message (
            ROWID, guid, text, attributedBody, handle_id, is_from_me, date, date_read,
            date_delivered, date_edited, date_retracted, is_read, is_sent, is_delivered,
            service, error, cache_has_attachments, associated_message_type,
            associated_message_guid, associated_message_emoji, item_type, subject,
            destination_caller_id, thread_originator_guid, message_summary_info
        ) VALUES (7, 'm7', 'Newest wal message', NULL, 1, 0, ?, 0, 0, 0, 0, 1, 1, 1,
                  'iMessage', 0, 0, 0, '', '', 0, '', '', '', NULL)
        """,
        (wal_date,),
    )
    conn.execute("INSERT INTO chat_message_join VALUES (1, 7)")
    conn.commit()
    snap = path.with_name("sms_snap.db")
    snap_wal = path.with_name("sms_snap.db-wal")
    snap.write_bytes(path.read_bytes())
    wal_source = path.with_name(path.name + "-wal")
    snap_wal.write_bytes(wal_source.read_bytes())
    conn.close()
    _require_wal_replay(snap, snap_wal)
    return snap, snap_wal


def _require_wal_replay(database: Path, wal: Path) -> None:
    """Fail the setup if the newest row is not sitting only in the WAL."""
    scratch = database.with_name("wal_check.db")
    scratch_wal = database.with_name("wal_check.db-wal")
    shutil.copyfile(database, scratch)
    shutil.copyfile(wal, scratch_wal)
    immutable = sqlite3.connect(scratch.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        texts = {row[0] for row in immutable.execute("SELECT text FROM message")}
    finally:
        immutable.close()
    if "Newest wal message" in texts:
        raise AssertionError("The test database stored the newest message in the main file, not the WAL.")
    replay = sqlite3.connect(scratch)
    try:
        replay.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        texts = {row[0] for row in replay.execute("SELECT text FROM message")}
    finally:
        replay.close()
    if "Newest wal message" not in texts:
        raise AssertionError("The test WAL did not replay onto its database.")


def _message(rowid, guid, text, body, handle_id, is_from_me, date, date_read, date_delivered, date_edited, is_read, is_sent, is_delivered, service, error, has_attachment, reaction, reaction_guid, subject, caller, summary):
    return (
        rowid, guid, text, body, handle_id, is_from_me, date, date_read, date_delivered,
        date_edited, is_read, is_sent, is_delivered, service, error, has_attachment,
        reaction, reaction_guid, "", subject, caller, "", summary,
    )


def _address_book(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.executescript(
        """
        CREATE TABLE ABPerson (
            ROWID INTEGER PRIMARY KEY,
            First TEXT,
            Last TEXT,
            Organization TEXT,
            StoreID INTEGER
        );
        CREATE TABLE ABMultiValue (
            UID INTEGER PRIMARY KEY,
            record_id INTEGER,
            property INTEGER,
            value TEXT
        );
        CREATE TABLE ABStore (
            ROWID INTEGER PRIMARY KEY,
            Name TEXT,
            MeIdentifier INTEGER
        );
        """
    )
    conn.execute("INSERT INTO ABStore VALUES (1, 'Local', 3)")
    conn.execute("INSERT INTO ABPerson VALUES (1, 'Alex', 'Rivera', '', 1)")
    conn.execute("INSERT INTO ABPerson VALUES (2, 'Sam', 'Lee', '', 1)")
    conn.execute("INSERT INTO ABPerson VALUES (3, 'Pat', 'Investigator', '', 1)")
    conn.execute("INSERT INTO ABMultiValue VALUES (1, 1, 3, '(555) 765-4321')")
    conn.execute("INSERT INTO ABMultiValue VALUES (2, 2, 4, 'sam@example.com')")
    conn.execute("INSERT INTO ABMultiValue VALUES (3, 3, 3, '+1 (555) 123-0000')")
    conn.commit()
    conn.close()
    return path


def _summary_blob(payload: dict) -> bytes:
    return plistlib.dumps(payload, fmt=plistlib.FMT_BINARY)


def _record_from(**fields) -> MessageRecord:
    row = {
        "rowid": 1,
        "guid": "edit-row",
        "handle": "+15557654321",
        "text": "current wording",
        "is_from_me": 1,
        "date": 0,
        "date_edited": 0,
        "date_retracted": 0,
        "associated_message_type": 0,
        "destination_caller_id": "+15551230000",
    }
    row.update(fields)

    class _Names:
        def name_for(self, _handle):
            return ""

    return _build_record(row, [], {}, _Names(), "+15551230000")


def _flowable_text(node) -> str:
    parts: list[str] = []

    def walk(item) -> None:
        if isinstance(item, str):
            parts.append(item)
            return
        if isinstance(item, Paragraph):
            parts.append(item.getPlainText())
        for child in getattr(item, "_content", None) or []:
            walk(child)
        for row in getattr(item, "_cellvalues", None) or []:
            for cell in row:
                if isinstance(cell, (list, tuple)):
                    for inner in cell:
                        walk(inner)
                else:
                    walk(cell)

    walk(node)
    return "\n".join(parts)


def _pdf_text(data: bytes) -> str:
    """Plain text from a reportlab PDF.

    Page content is ASCII85 and then Flate compressed. Literal strings in
    that content are the words drawn on the page.
    """
    import base64
    import re
    import zlib

    pieces: list[str] = []
    for match in re.finditer(rb"(?<![A-Za-z])stream\r?\n", data):
        end = data.find(b"endstream", match.end())
        if end < 0:
            continue
        raw = data[match.end():end]
        if raw.endswith(b"\r\n"):
            raw = raw[:-2]
        elif raw.endswith((b"\n", b"\r")):
            raw = raw[:-1]
        header = data[max(0, match.start() - 240):match.start()]
        payload = raw
        if b"ASCII85Decode" in header:
            try:
                payload = base64.a85decode(payload, adobe=True)
            except Exception:
                continue
        if b"FlateDecode" in header:
            try:
                payload = zlib.decompress(payload)
            except zlib.error:
                continue
        pieces.append(payload.decode("latin-1", errors="ignore"))
    return "\n".join(pieces)


class EditHistoryTests(unittest.TestCase):
    def test_edit_history_without_date_edited_is_still_an_edit(self):
        record = _record_from(
            date_edited=0,
            message_summary_info=_summary_blob(
                {"ec": {"0": [{"t": typedstream_string("sent first")}]}}
            ),
        )
        self.assertTrue(record.edited)
        self.assertIsNone(record.edited_at)
        self.assertEqual(record.earlier_text, "sent first")
        self.assertFalse(any("not in message_summary_info" in note for note in record.parse_notes))

    def test_date_edited_without_history_does_not_keep_spam_or_trustkit(self):
        record = _record_from(
            date_edited=apple_nano(eastern(2026, 7, 15, 13, 0)),
            message_summary_info=_summary_blob(
                {
                    "spamFilteringMessageFlags": "AppleSMSSpamFilter/Junk",
                    "trustkit": {
                        "TSKConfiguration": "TrustKitPublicKeyPin",
                        "report": b"TrustKitEmbeddedBlob-not-message-text",
                    },
                    "ams": "tapback-associated-summary",
                }
            ),
        )
        self.assertTrue(record.edited)
        self.assertEqual(record.earlier_text, "")
        self.assertTrue(any("not in message_summary_info" in note for note in record.parse_notes))
        joined = " ".join(record.parse_notes)
        self.assertNotIn("TrustKit", joined)
        self.assertNotIn("SpamFilter", joined)

    def test_parts_stay_in_numeric_order_and_current_wording_is_dropped(self):
        blob = _summary_blob(
            {
                "ec": {
                    "10": [{"t": typedstream_string("part ten")}],
                    "2": [
                        {"t": typedstream_string("part two original")},
                        {"t": "current wording"},
                    ],
                },
                "trustkit": "TrustKitPublicKeyPin",
            }
        )
        has_history, earlier = _edit_history(blob, "current wording")
        self.assertTrue(has_history)
        self.assertEqual(earlier, "part two original || part ten")

    def test_unsent_wording_still_comes_from_edit_history(self):
        record = _record_from(
            text=None,
            date_retracted=apple_nano(eastern(2026, 7, 15, 13, 5)),
            message_summary_info=_summary_blob(
                {"ec": {"0": [{"t": typedstream_string("sent then unsent")}]}}
            ),
        )
        self.assertTrue(record.unsent)
        self.assertEqual(record.earlier_text, "sent then unsent")
        self.assertTrue(any("unsent" in note.lower() for note in record.parse_notes))

    def test_pdf_shows_earlier_text_only_when_the_message_was_edited(self):
        font, bold, _unicode = _register_fonts()
        styles = _styles(font, bold)
        edited = _pdf_message(edited=True, earlier_text="old wording")
        untouched = _pdf_message(
            edited=False,
            earlier_text="TrustKitPublicKeyPin AppleSMSSpamFilter/Junk",
        )
        edited_without_history = _pdf_message(edited=True, earlier_text="")
        shown = _flowable_text(_bubble(edited, styles, Path("."), [], True))
        hidden = _flowable_text(_bubble(untouched, styles, Path("."), [], True))
        marked = _flowable_text(_bubble(edited_without_history, styles, Path("."), [], False))
        self.assertIn("Earlier text: old wording", shown)
        self.assertNotIn("Earlier text", hidden)
        self.assertNotIn("TrustKit", hidden)
        self.assertNotIn("SpamFilter", hidden)
        self.assertIn("Edited", marked)
        self.assertNotIn("Earlier text", marked)

        folder = Path(tempfile.mkdtemp(prefix="hpi_pdf_edit_"))
        try:
            pdf_path = folder / "conversation.pdf"
            build_pdf(pdf_path, [edited, untouched], ["HPi test"], "header")
            extracted = _pdf_text(pdf_path.read_bytes())
        finally:
            shutil.rmtree(folder)
        self.assertEqual(extracted.count("Earlier text"), 1)
        self.assertIn("Edited. Earlier text: old wording", extracted)
        self.assertNotIn("TrustKitPublicKeyPin", extracted)
        self.assertNotIn("AppleSMSSpamFilter", extracted)


class LongMessagePdfTests(unittest.TestCase):
    def test_chunks_cap_lines_as_well_as_characters(self):
        short_lines = "\n".join(f"line-{index:03d}" for index in range(80))
        pieces = _chunks(short_lines)
        self.assertGreater(len(pieces), 1)
        for piece in pieces:
            self.assertLessEqual(piece.count("\n"), 30)
            self.assertLessEqual(len(piece), 1400)
        self.assertEqual("".join(pieces), short_lines)

        long_line = "M" * 5000
        pieces = _chunks(long_line)
        self.assertEqual("".join(pieces), long_line)
        self.assertTrue(all(len(piece) <= 1400 for piece in pieces))

    def test_long_messages_continue_onto_the_next_page(self):
        paragraph = "LONG-START " + ("word " * 2500) + "LONG-END"
        lines = "\n".join(f"row-{index:03d}" for index in range(90))
        earlier = "EARLIER-START " + ("prior " * 2000) + "EARLIER-END"
        messages = [
            _pdf_message(text=paragraph, is_from_me=False),
            _pdf_message(guid="out", text=lines, is_from_me=True, sender="Me"),
            _pdf_message(
                guid="edit",
                text="after the edit",
                edited=True,
                earlier_text=earlier,
                is_from_me=True,
                sender="Me",
            ),
        ]
        folder = Path(tempfile.mkdtemp(prefix="hpi_pdf_long_"))
        try:
            pdf_path = folder / "conversation.pdf"
            build_pdf(pdf_path, messages, ["HPi test"], "header")
            data = pdf_path.read_bytes()
        finally:
            shutil.rmtree(folder)
        self.assertGreaterEqual(_pdf_page_count(data), 2)
        extracted = _pdf_text(data)
        self.assertIn("LONG-START", extracted)
        self.assertIn("LONG-END", extracted)
        self.assertIn("row-000", extracted)
        self.assertIn("row-089", extracted)
        self.assertEqual(extracted.count("Earlier text"), 1)
        self.assertIn("EARLIER-START", extracted)
        self.assertIn("EARLIER-END", extracted)

    def test_photo_and_long_text_are_not_one_unsplittable_block(self):
        folder = Path(tempfile.mkdtemp(prefix="hpi_pdf_photo_"))
        try:
            photo = folder / "tall.jpg"
            Image.new("RGB", (2000, 3000), (30, 50, 90)).save(photo, format="JPEG")
            attachment = AttachmentRef(
                filename_on_device="photo.jpg",
                relative_path="photo.jpg",
                transfer_name="photo.jpg",
                mime_type="image/jpeg",
                total_bytes=photo.stat().st_size,
                uti="public.jpeg",
                saved_as="photo.jpg",
                local_path=str(photo),
                note="image/jpeg",
            )
            incoming = _pdf_message(
                sender="Joceline",
                text="JOCELINE-START\n" + ("a line of the message\n" * 40) + "JOCELINE-END",
                attachments=[attachment],
            )
            outgoing = _pdf_message(
                guid="me-long",
                sender="Me",
                is_from_me=True,
                text="ME-START " + ("word " * 4000) + "ME-END",
            )
            font, bold, _unicode = _register_fonts()
            styles = _styles(font, bold)
            for message in (incoming, outgoing):
                bubble = _bubble(message, styles, folder, [], True)
                table = bubble._content[0] if hasattr(bubble, "_content") else bubble
                self.assertGreater(len(table._cellvalues), 1)
                self.assertEqual(len(table._cellvalues[0]), 2)
                for row in table._cellvalues:
                    for cell in row:
                        self.assertNotEqual(type(cell).__name__, "Table")
            pdf_path = folder / "conversation.pdf"
            build_pdf(pdf_path, [incoming, outgoing], ["HPi test"], "header")
            data = pdf_path.read_bytes()
        finally:
            shutil.rmtree(folder)
        self.assertGreaterEqual(_pdf_page_count(data), 2)
        self.assertTrue(b"/Subtype /Image" in data or b"DCTDecode" in data)
        extracted = _pdf_text(data)
        self.assertIn("JOCELINE-START", extracted)
        self.assertIn("JOCELINE-END", extracted)
        self.assertIn("ME-START", extracted)
        self.assertIn("ME-END", extracted)


def _pdf_page_count(data: bytes) -> int:
    import re

    return len(re.findall(rb"/Type /Page[^s]", data))


def _pdf_message(**overrides) -> MessageRecord:
    values = dict(
        rowid=1,
        guid="pdf-row",
        kind="message",
        when=None,
        date_raw="",
        sender="Alex Rivera",
        sender_address="+15557654321",
        is_from_me=False,
        service="iMessage",
        text="current wording",
        text_source="text column",
        subject="",
        delivery_status="Received",
        delivered_at=None,
        date_delivered_raw="",
        read_status="",
        read_at=None,
        date_read_raw="",
        edited=False,
        edited_at=None,
        earlier_text="",
        unsent=False,
        reply_to_guid="",
        reaction_to_guid="",
    )
    values.update(overrides)
    return MessageRecord(**values)


if __name__ == "__main__":
    unittest.main()
