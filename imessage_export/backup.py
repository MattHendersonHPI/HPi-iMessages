"""Find an iPhone backup on this PC and copy the files we need out of it.

Apple Devices (and older iTunes) store a backup as a folder of hashed file
names plus four files that keep their real names: Info.plist, Manifest.plist,
Status.plist, and Manifest.db. Manifest.db is the index. Its Files table maps
a domain and a relative path to a 40-character SHA-1 file name. The messages
database is HomeDomain, Library/SMS/sms.db. That hash is the same in every
backup of this kind:

    SHA1("HomeDomain-Library/SMS/sms.db")
        = 3d0d7e5fb2ce288813306e4d4636395e047a3d28

The file then sits at <backup>/<first two chars>/<hash>. Some backups use a
Snapshot subfolder, or the older flat layout, so those are checked too.

Two rules keep the backup itself intact:

1. Manifest.db and sms.db are usually in WAL mode. The -wal file is stored
   under its own hash, not next to the database. SQLite only replays a log
   that sits beside the database under the matching name. Opening the
   original where it lies either misses the newest messages, or writes new
   -wal and -shm files into the backup. Both copies are made in a temp
   folder, the log is applied to the copy, and the backup folder is never
   opened as a database.

2. An encrypted backup encrypts Manifest.db and every file. Info.plist and
   Manifest.plist stay readable, which is how the device name can be shown
   before a password is typed. Decryption uses the backup password in memory
   and does not write it anywhere. The decrypted Manifest.db lives only in
   the temp folder the decryption library removes on close.

Message attachments are in MediaDomain, not HomeDomain, under
Library/SMS/Attachments/.... The filename column in sms.db starts with "~/",
and that prefix is not part of the backup path.
"""

from __future__ import annotations

import hashlib
import os
import plistlib
import shutil
import sqlite3
import stat
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .errors import ExportError
from .timeutil import format_eastern

SMS_DB = "Library/SMS/sms.db"
SMS_WAL = "Library/SMS/sms.db-wal"
ADDRESS_BOOK = "Library/AddressBook/AddressBook.sqlitedb"
ADDRESS_BOOK_WAL = "Library/AddressBook/AddressBook.sqlitedb-wal"
HOME_DOMAIN = "HomeDomain"
MEDIA_DOMAIN = "MediaDomain"

# Shown when a Product Type is one of these. The raw identifier is always
# kept as well, so an unknown model is still identified.
PRODUCT_NAMES = {
    "iPhone14,7": "iPhone 14",
    "iPhone14,8": "iPhone 14 Plus",
    "iPhone15,2": "iPhone 14 Pro",
    "iPhone15,3": "iPhone 14 Pro Max",
    "iPhone15,4": "iPhone 15",
    "iPhone15,5": "iPhone 15 Plus",
    "iPhone16,1": "iPhone 15 Pro",
    "iPhone16,2": "iPhone 15 Pro Max",
    "iPhone17,1": "iPhone 16 Pro",
    "iPhone17,2": "iPhone 16 Pro Max",
    "iPhone17,3": "iPhone 16",
    "iPhone17,4": "iPhone 16 Plus",
    "iPhone17,5": "iPhone 16e",
}

SQLITE_HEADER = b"SQLite format 3\x00"


@dataclass
class BackupInfo:
    """What can be known about a backup before any password is used."""

    path: Path
    device_name: str
    product_type: str
    product_version: str
    phone_number: str
    serial_number: str
    last_backup: datetime | None
    encrypted: bool
    snapshot_state: str
    manifest_plist_sha256: str
    info_plist_sha256: str
    manifest_db_sha256: str

    @property
    def model_label(self) -> str:
        name = PRODUCT_NAMES.get(self.product_type)
        if name:
            return f"{name} ({self.product_type})"
        return self.product_type or "Unknown model"

    @property
    def summary(self) -> str:
        when = format_eastern(self.last_backup) or "backup date unknown"
        lock = "encrypted" if self.encrypted else "not encrypted"
        return (
            f"{self.device_name or 'Unnamed iPhone'} · {self.model_label} · "
            f"iOS {self.product_version or '?'} · {when} · {lock}"
        )


@dataclass
class LocatedFile:
    file_id: str
    domain: str
    relative_path: str
    stored_path: Path | None
    stored_sha256: str


@dataclass
class BackupSession:
    """A temp working copy of one backup's message database.

    Create this on the same thread that will later call extract methods.
    The encrypted-backup library keeps its index connection on that thread.
    """

    info: BackupInfo
    work_dir: tempfile.TemporaryDirectory
    sms_path: Path
    address_book_path: Path | None
    encrypted_reader: object | None
    manifest: "ManifestIndex"
    sms_location: LocatedFile | None
    wal_applied: bool
    contacts: object = None
    notes: list[str] = field(default_factory=list)

    def close(self) -> None:
        """Drop decrypted working copies. The backup folder is not touched."""
        self.manifest.close()
        reader = self.encrypted_reader
        self.encrypted_reader = None
        if reader is not None:
            cleanup = getattr(reader, "_cleanup", None)
            if cleanup is not None:
                try:
                    cleanup()
                except Exception:
                    # The library also tries to remove its temp folder from
                    # __del__. A failure here must not hide the export result.
                    pass
        try:
            self.work_dir.cleanup()
        except Exception:
            pass

    def pull(self, relative_path: str, domains: list[str], dest: Path) -> bool:
        """Copy one backup file into dest. Return False if it is not there.

        domains is tried in order. Attachments are looked up in MediaDomain
        first because that is where iOS stores them. HomeDomain is the
        fallback for older layouts.
        """
        located = self._locate(relative_path, domains)
        if located is None:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        if self.info.encrypted:
            return self._pull_encrypted(located, dest)
        if located.stored_path is None:
            return False
        shutil.copyfile(located.stored_path, dest)
        return True

    def _locate(self, relative_path: str, domains: list[str]) -> LocatedFile | None:
        for domain in domains:
            hit = self.manifest.lookup(relative_path, domain)
            if hit is not None:
                return self._stored(hit, relative_path)
        hit = self.manifest.lookup(relative_path, None)
        if hit is None:
            return None
        return self._stored(hit, relative_path)

    def _stored(self, hit: tuple[str, str], relative_path: str) -> LocatedFile:
        file_id, domain = hit
        stored = find_on_disk(self.info.path, file_id)
        digest = sha256_file(stored) if stored is not None else ""
        return LocatedFile(file_id, domain, relative_path, stored, digest)

    def _pull_encrypted(self, located: LocatedFile, dest: Path) -> bool:
        reader = self.encrypted_reader
        if reader is None:
            raise ExportError("The encrypted backup was closed before the file was copied.")
        try:
            reader.extract_file(
                relative_path=located.relative_path,
                domain_like=located.domain,
                output_filename=str(dest),
            )
        except FileNotFoundError:
            return False
        except Exception as exc:
            if dest.exists():
                dest.unlink()
            raise ExportError(
                f"Could not decrypt {located.relative_path}. "
                f"{_scrub(exc, None)}"
            ) from exc
        return dest.is_file()


class ManifestIndex:
    """Read-only view of Manifest.db, plaintext or already decrypted."""

    def __init__(self, connection: sqlite3.Connection | None = None, encrypted_reader: object | None = None):
        self._connection = connection
        self._reader = encrypted_reader
        self._has_flags = True

    def lookup(self, relative_path: str, domain: str | None) -> tuple[str, str] | None:
        sql = "SELECT fileID, domain FROM Files WHERE relativePath = ?"
        params: list[object] = [relative_path]
        if domain:
            sql += " AND domain = ?"
            params.append(domain)
        if self._has_flags:
            sql += " AND flags = 1"
        sql += " ORDER BY domain LIMIT 1"
        row = self._query(sql, params)
        if row is None and " AND flags = 1" in sql:
            # Some backups use a flags value other than 1 for a normal file.
            row = self._query(sql.replace(" AND flags = 1", ""), params)
        if row is None:
            return None
        file_id = str(row[0]).strip().lower()
        return file_id, str(row[1])

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    def _query(self, sql: str, params: list[object]):
        try:
            return self._execute(sql, params)
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if "flags" in message and "no such column" in message:
                self._has_flags = False
                return self._execute(sql.replace(" AND flags = 1", ""), params)
            raise ExportError(
                "Manifest.db does not look like an iPhone backup index. "
                f"The Files table could not be read ({exc})."
            ) from exc

    def _execute(self, sql: str, params: list[object]):
        if self._connection is not None:
            return self._connection.execute(sql, params).fetchone()
        if self._reader is None:
            return None
        with self._reader.manifest_db_cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchone()


def default_backup_roots() -> list[Path]:
    """Folders Apple uses on Windows. A machine can have more than one."""
    roots: list[Path] = []
    home = Path.home()
    appdata = os.environ.get("APPDATA")
    candidates = [
        home / "Apple" / "MobileSync" / "Backup",
    ]
    if appdata:
        appdata_path = Path(appdata)
        candidates.append(appdata_path / "Apple Computer" / "MobileSync" / "Backup")
        candidates.append(appdata_path / "Apple" / "MobileSync" / "Backup")
    seen: set[str] = set()
    for candidate in candidates:
        try:
            resolved = str(candidate.resolve()).lower()
        except OSError:
            resolved = str(candidate).lower()
        if resolved in seen:
            continue
        seen.add(resolved)
        roots.append(candidate)
    return roots


def discover_backups(extra_roots: list[Path] | None = None) -> list[BackupInfo]:
    """Return every device folder under the usual backup locations."""
    found: list[BackupInfo] = []
    seen: set[str] = set()
    for root in [*default_backup_roots(), *(extra_roots or [])]:
        if not root.exists():
            continue
        for folder in _device_folders(root):
            key = str(folder.resolve()).lower()
            if key in seen:
                continue
            seen.add(key)
            found.append(read_backup_info(folder))
    found.sort(key=lambda item: item.last_backup or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return found


def backups_from_choice(path: Path) -> list[BackupInfo]:
    """Accept either one device folder or a parent that contains several."""
    folders = _device_folders(path)
    if not folders:
        raise ExportError(
            f"{path} is not an iPhone backup folder. Choose the device folder "
            "(it contains Manifest.plist) or the Backup folder that contains it."
        )
    return [read_backup_info(folder) for folder in folders]


def read_backup_info(folder: Path) -> BackupInfo:
    folder = folder.resolve()
    manifest_plist = folder / "Manifest.plist"
    if not manifest_plist.is_file():
        raise ExportError(f"{folder} has no Manifest.plist, so it is not an iPhone backup.")
    try:
        with manifest_plist.open("rb") as handle:
            manifest = plistlib.load(handle)
    except Exception as exc:
        raise ExportError(f"Could not read Manifest.plist in {folder}. {exc}") from exc
    info_path = folder / "Info.plist"
    info: dict = {}
    if info_path.is_file():
        try:
            with info_path.open("rb") as handle:
                loaded = plistlib.load(handle)
            if isinstance(loaded, dict):
                info = loaded
        except Exception as exc:
            raise ExportError(f"Could not read Info.plist in {folder}. {exc}") from exc
    status = _load_plist(folder / "Status.plist")
    last_backup = _as_datetime(info.get("Last Backup Date"))
    manifest_db = folder / "Manifest.db"
    return BackupInfo(
        path=folder,
        device_name=str(info.get("Device Name") or info.get("Display Name") or "").strip(),
        product_type=str(info.get("Product Type") or "").strip(),
        product_version=str(info.get("Product Version") or "").strip(),
        phone_number=str(info.get("Phone Number") or "").strip(),
        serial_number=str(info.get("Serial Number") or "").strip(),
        last_backup=last_backup,
        encrypted=bool(manifest.get("IsEncrypted")),
        snapshot_state=str(status.get("SnapshotState") or "").strip(),
        manifest_plist_sha256=sha256_file(manifest_plist),
        info_plist_sha256=sha256_file(info_path) if info_path.is_file() else "",
        manifest_db_sha256=sha256_file(manifest_db) if manifest_db.is_file() else "",
    )


def open_backup(info: BackupInfo, password: str, progress=None) -> BackupSession:
    """Copy sms.db (and the address book) into a temp folder and open them.

    password is used only when the backup is encrypted. It is not written to
    the session, the log, or the temp folder. For an unencrypted backup the
    argument is ignored.
    """
    _report(progress, "Preparing a working copy. The backup folder is not modified.")
    work = tempfile.TemporaryDirectory(prefix="hpi_imessage_")
    work_path = Path(work.name)
    try:
        if info.encrypted:
            reader, manifest = _open_encrypted(info, password, progress)
        else:
            reader = None
            manifest = _open_plain_manifest(info, work_path)
        session = BackupSession(
            info=info,
            work_dir=work,
            sms_path=work_path / "sms.db",
            address_book_path=None,
            encrypted_reader=reader,
            manifest=manifest,
            sms_location=None,
            wal_applied=False,
        )
        _materialize_messages(session, work_path, progress)
        _materialize_address_book(session, work_path, progress)
        if info.snapshot_state and info.snapshot_state.lower() != "finished":
            session.notes.append(
                f"Status.plist SnapshotState is {info.snapshot_state!r}, not 'finished'. "
                "The backup may be incomplete. The export continues because the message "
                "database is present."
            )
        _attach_contacts(session)
        return session
    except Exception:
        manifest_to_close = locals().get("manifest")
        if manifest_to_close is not None:
            manifest_to_close.close()
        reader_to_close = locals().get("reader")
        if reader_to_close is not None:
            cleanup = getattr(reader_to_close, "_cleanup", None)
            if cleanup is not None:
                try:
                    cleanup()
                except Exception:
                    pass
        work.cleanup()
        raise


def _attach_contacts(session: BackupSession) -> None:
    """Names come from the address book. A failure here leaves numbers as-is."""
    from .contacts import load_contacts

    book = load_contacts(session.address_book_path)
    session.contacts = book
    if book.note and not any(book.note in note for note in session.notes):
        if not (session.address_book_path is None and "address book" in book.note.lower()):
            session.notes.append(book.note)
    if book.owner_name:
        session.notes.append(f"Address book Me card: {book.owner_name}.")


def file_id_for(domain: str, relative_path: str) -> str:
    """SHA-1 name Apple gives a backup file. Lowercase hex, 40 characters."""
    return hashlib.sha1(f"{domain}-{relative_path}".encode("utf-8")).hexdigest()


def find_on_disk(backup_dir: Path, file_id: str) -> Path | None:
    """Find a hashed file in the layouts Apple and recent iOS have used."""
    file_id = file_id.strip().lower()
    if len(file_id) < 2:
        return None
    relatives = [
        Path(file_id[:2]) / file_id,
        Path(file_id),
        Path("Snapshot") / file_id[:2] / file_id,
        Path("Snapshot") / file_id,
    ]
    for relative in relatives:
        candidate = backup_dir / relative
        if candidate.is_file():
            return candidate
    return None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def attachment_relative_path(filename: str) -> str:
    """Turn the on-device filename into the path stored in the backup index.

    sms.db stores paths like ~/Library/SMS/Attachments/... . The backup hash
    is computed without the tilde. A few rows use an absolute /var/mobile path.
    """
    path = filename.replace("\\", "/").strip()
    if path.startswith("~/"):
        path = path[2:]
    for prefix in ("/private/var/mobile/", "/var/mobile/"):
        if path.startswith(prefix):
            path = path[len(prefix) :]
    return path.lstrip("/")


def open_readonly(path: Path) -> sqlite3.Connection:
    """Open a SQLite file without creating a journal beside it."""
    uri = path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    return connection


def _device_folders(path: Path) -> list[Path]:
    if not path.exists():
        return []
    if (path / "Manifest.plist").is_file():
        return [path]
    folders = []
    try:
        children = list(path.iterdir())
    except OSError:
        return []
    for child in children:
        if child.is_dir() and (child / "Manifest.plist").is_file():
            folders.append(child)
    return folders


def _open_plain_manifest(info: BackupInfo, work_path: Path) -> ManifestIndex:
    source = info.path / "Manifest.db"
    if not source.is_file():
        raise ExportError(
            f"{info.path} has no Manifest.db. The backup is incomplete, so the "
            "message database cannot be located. Make the backup again and wait "
            "until Apple Devices finishes."
        )
    dest = work_path / "Manifest.db"
    shutil.copyfile(source, dest)
    _make_writable(dest)
    wal = info.path / "Manifest.db-wal"
    if wal.is_file():
        wal_dest = work_path / "Manifest.db-wal"
        shutil.copyfile(wal, wal_dest)
        _make_writable(wal_dest)
    _checkpoint(dest)
    connection = open_readonly(dest)
    return ManifestIndex(connection=connection)


def _open_encrypted(info: BackupInfo, password: str, progress) -> tuple[object, ManifestIndex]:
    if not password:
        raise ExportError(
            "This backup is encrypted. Enter the backup password you set in "
            "Apple Devices. It is not the iPhone passcode. It is used only in "
            "memory for this run and is not saved."
        )
    _report(progress, "Checking the backup password. This can take several seconds.")
    try:
        from iphone_backup_decrypt import (
            BackupNotEncryptedError,
            EncryptedBackup,
            IncorrectPassphraseError,
            NotABackupFolderError,
        )
    except ImportError as exc:
        raise ExportError(
            "This backup is encrypted, and the decryption library is not installed. "
            "From the project folder run: pip install iphone-backup-decrypt"
        ) from exc
    try:
        reader = EncryptedBackup(backup_directory=str(info.path), passphrase=password)
        reader.test_decryption()
    except IncorrectPassphraseError as exc:
        raise ExportError(
            "That backup password was not accepted. Nothing was exported. "
            "It is the password you set for Encrypt Local Backup, not the iPhone passcode."
        ) from exc
    except BackupNotEncryptedError as exc:
        raise ExportError(
            "Manifest.plist says this backup is encrypted, but the decryption "
            "library does not see an encrypted backup."
        ) from exc
    except NotABackupFolderError as exc:
        raise ExportError(f"This folder is not an iPhone backup. {exc}") from exc
    except ExportError:
        raise
    except Exception as exc:
        raise ExportError(
            "The backup could not be decrypted. Check the password you set in "
            "Apple Devices. If the device is still available, you can set a new "
            "backup password on the phone and make a fresh backup. A forgotten "
            f"password cannot be recovered. Detail: {_scrub(exc, password)}"
        ) from exc
    return reader, ManifestIndex(encrypted_reader=reader)


def _materialize_messages(session: BackupSession, work_path: Path, progress) -> None:
    _report(progress, "Copying the message database out of the backup.")
    located = session._locate(SMS_DB, [HOME_DOMAIN])
    if located is None:
        raise ExportError(
            "Manifest.db has no Library/SMS/sms.db in HomeDomain. Messages are "
            "included in both encrypted and unencrypted local backups, so this "
            "usually means the backup did not finish. In Apple Devices, run "
            "Back Up Now again and wait until it completes."
        )
    if located.stored_path is None and not session.info.encrypted:
        raise ExportError(
            "Manifest.db lists the message database, but the file is not in the "
            f"backup folder (file id {located.file_id}). The backup looks incomplete."
        )
    session.sms_location = located
    dest = work_path / "sms.db"
    if not session.pull(SMS_DB, [HOME_DOMAIN], dest):
        raise ExportError("The message database could not be copied out of the backup.")
    _assert_sqlite(dest, "sms.db")
    wal_dest = work_path / "sms.db-wal"
    wal_copied = session.pull(SMS_WAL, [HOME_DOMAIN], wal_dest)
    wal_mode = _is_wal_mode(dest)
    if wal_copied:
        try:
            _checkpoint(dest)
            session.wal_applied = True
            session.notes.append(
                "Applied sms.db-wal onto a working copy so the newest messages "
                "are included. The backup itself was not modified."
            )
        except sqlite3.DatabaseError as exc:
            if wal_dest.exists():
                wal_dest.unlink()
            session.notes.append(
                "sms.db-wal was present but could not be applied to the working "
                f"copy ({exc}). The export uses the main database file only, so "
                "the newest messages may be missing."
            )
    elif wal_mode:
        session.notes.append(
            "sms.db is in write-ahead-log mode, but this backup has no sms.db-wal. "
            "The newest messages may be absent. The export contains only what is "
            "in the main database file."
        )
    else:
        session.notes.append(
            "This backup has no sms.db-wal file. That is normal when the phone "
            "had already folded recent writes into sms.db."
        )
    _remove_sidecars(dest)


def _materialize_address_book(session: BackupSession, work_path: Path, progress) -> None:
    _report(progress, "Copying the address book, if the backup has one.")
    dest = work_path / "AddressBook.sqlitedb"
    if not session.pull(ADDRESS_BOOK, [HOME_DOMAIN], dest):
        session.notes.append(
            "No address book was found in this backup. Conversations are listed "
            "by phone number or email."
        )
        return
    try:
        _assert_sqlite(dest, "AddressBook.sqlitedb")
    except ExportError as exc:
        session.notes.append(str(exc) + " Names were left blank.")
        dest.unlink(missing_ok=True)
        return
    wal_dest = work_path / "AddressBook.sqlitedb-wal"
    if session.pull(ADDRESS_BOOK_WAL, [HOME_DOMAIN], wal_dest):
        try:
            _checkpoint(dest)
        except sqlite3.DatabaseError:
            wal_dest.unlink(missing_ok=True)
            session.notes.append(
                "The address-book write-ahead log could not be applied. "
                "Contacts added just before the backup may be missing."
            )
    _remove_sidecars(dest)
    session.address_book_path = dest


def _checkpoint(database: Path) -> None:
    """Fold a -wal into a working copy. Caller must pass a copy, never the backup."""
    _make_writable(database)
    connection = sqlite3.connect(database)
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("PRAGMA journal_mode = DELETE")
        connection.commit()
    finally:
        connection.close()


def _assert_sqlite(path: Path, label: str) -> None:
    with path.open("rb") as handle:
        header = handle.read(16)
    if header != SQLITE_HEADER:
        raise ExportError(
            f"{label} is not a readable SQLite database. If the backup is "
            "encrypted, check the password. If it is not, the backup may be damaged."
        )


def _is_wal_mode(path: Path) -> bool:
    """Offset 18 of the SQLite header is the write format version.

    1 is a rollback journal. 2 means the database is in WAL mode. The check
    runs on the working copy, before that copy is checkpointed.
    """
    with path.open("rb") as handle:
        header = handle.read(20)
    return len(header) >= 20 and header[18] == 2


def _remove_sidecars(database: Path) -> None:
    for suffix in ("-wal", "-shm"):
        sidecar = database.with_name(database.name + suffix)
        if sidecar.exists():
            sidecar.unlink()


def _make_writable(path: Path) -> None:
    try:
        path.chmod(stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass


def _load_plist(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as handle:
            loaded = plistlib.load(handle)
    except Exception:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _as_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return None


def _report(progress, message: str) -> None:
    if progress is not None:
        progress(message)


def _scrub(exc: BaseException, password: str | None) -> str:
    text = f"{type(exc).__name__}: {exc}"
    if password:
        text = text.replace(password, "[password]")
    return text
