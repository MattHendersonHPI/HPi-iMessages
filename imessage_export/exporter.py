"""Export one conversation to a folder of CSV, PDF, attachments, and hashes.

The backup directory is only read. Working copies of the databases stay in a
temp folder owned by the BackupSession. Output is written to a hidden partial
folder and renamed only after the hash files exist, so a failed run does not
leave a folder that looks finished.
"""

from __future__ import annotations

import platform
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import __version__
from .backup import HOME_DOMAIN, MEDIA_DOMAIN, BackupSession
from .errors import ExportError
from .messages import Conversation, MessageRecord, list_conversations, load_messages
from .report import build_pdf, write_csv, write_log, write_sha256_sums
from .timeutil import EASTERN, describe_range, file_stamp, format_eastern, parse_date_range

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


@dataclass
class ExportResult:
    folder: Path
    message_count: int
    attachment_copied: int
    attachment_missing: int
    log_sha256: str
    notes: list[str] = field(default_factory=list)


def conversations_for(session: BackupSession) -> list[Conversation]:
    if session.contacts is None:
        raise ExportError("The backup was closed before the conversation list was read.")
    return list_conversations(session.sms_path, session.contacts)


def export_conversation(
    session: BackupSession,
    conversation: Conversation,
    start_text: str,
    end_text: str,
    output_root: Path,
    progress=None,
) -> ExportResult:
    """Write one thread into a new folder under output_root."""
    try:
        start, end = parse_date_range(start_text, end_text)
    except ValueError as exc:
        raise ExportError(str(exc)) from exc
    output_root = output_root.resolve()
    if not output_root.exists():
        output_root.mkdir(parents=True, exist_ok=True)
    if not output_root.is_dir():
        raise ExportError(f"{output_root} is not a folder.")
    if _is_inside(output_root, session.info.path):
        raise ExportError(
            "Choose an output folder that is not inside the backup. "
            "Writing the export into the backup would mix it with the source."
        )
    _report(progress, "Reading messages.")
    if session.contacts is None:
        raise ExportError("The backup was closed before the export started.")
    messages, counts = load_messages(
        session.sms_path,
        conversation.chat_id,
        session.contacts,
        session.info.phone_number,
        start,
        end,
    )
    if not messages:
        _raise_empty(counts)
    folder_name = _export_folder_name(conversation.label)
    final = _unique_dir(output_root / folder_name)
    partial = output_root / f".partial_{final.name}"
    if partial.exists():
        shutil.rmtree(partial)
    partial.mkdir()
    try:
        copied, missing = _copy_attachments(session, messages, partial, progress)
        _report(progress, "Writing the CSV.")
        write_csv(partial / "messages.csv", messages)
        _report(progress, "Writing the PDF.")
        cover = _cover(session, conversation, start_text, end_text, messages, copied, missing)
        header = f"HPi export · {conversation.label}"
        preview_notes = build_pdf(partial / "conversation.pdf", messages, cover, header)
        hashed = [partial / "messages.csv", partial / "conversation.pdf"]
        attachment_dir = partial / "attachments"
        if attachment_dir.is_dir():
            hashed.extend(path for path in attachment_dir.rglob("*") if path.is_file())
        _report(progress, "Hashing the export.")
        sums_hash = write_sha256_sums(partial, hashed)
        run_at = datetime.now(EASTERN)
        log = _log(
            session=session,
            conversation=conversation,
            start_text=start_text,
            end_text=end_text,
            messages=messages,
            counts=counts,
            copied=copied,
            missing=missing,
            preview_notes=preview_notes,
            sums_hash=sums_hash,
            run_at=run_at,
            output_folder=final,
        )
        log_hash = write_log(partial, log)
        _publish(partial, final)
    except Exception:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    notes = list(session.notes)
    notes.extend(preview_notes)
    return ExportResult(
        folder=final,
        message_count=len(messages),
        attachment_copied=copied,
        attachment_missing=missing,
        log_sha256=log_hash,
        notes=notes,
    )


def _copy_attachments(session, messages: list[MessageRecord], folder: Path, progress) -> tuple[int, int]:
    total = sum(len(message.attachments) for message in messages)
    copied = 0
    missing = 0
    sequence = 0
    seen = 0
    destination = folder / "attachments"
    for message in messages:
        for attachment in message.attachments:
            seen += 1
            _report(progress, f"Copying attachment {seen} of {total}.")
            sequence += 1
            if not attachment.relative_path or ".." in Path(attachment.relative_path).parts:
                attachment.note = (
                    "MISSING: sms.db did not give a usable path for this attachment."
                )
                missing += 1
                continue
            name = _attachment_name(message, attachment, sequence)
            target = destination / name
            try:
                found = session.pull(
                    attachment.relative_path,
                    [MEDIA_DOMAIN, HOME_DOMAIN],
                    target,
                )
            except ExportError as exc:
                attachment.note = f"MISSING: {exc}"
                missing += 1
                if target.exists():
                    target.unlink()
                continue
            if not found or not target.is_file():
                label = attachment.transfer_name or Path(attachment.relative_path).name
                attachment.note = (
                    f"MISSING: {label} is listed in sms.db but is not in this backup. "
                    "That is normal when the photo or video was never downloaded to the phone, "
                    "or was deleted before the backup."
                )
                missing += 1
                continue
            relative = target.relative_to(folder).as_posix()
            attachment.saved_as = relative
            attachment.local_path = str(target)
            kind = _file_kind(target, attachment.mime_type)
            if kind == "image":
                note = "image preview embedded; original bytes copied"
            elif kind == "video":
                note = "video copied, not embedded in the PDF"
            elif kind == "audio":
                note = "audio copied, not embedded in the PDF"
            else:
                note = "file copied"
            size = target.stat().st_size
            if size == 0:
                note += ". The copied file is empty"
            if attachment.total_bytes is not None and attachment.total_bytes != size:
                note += (
                    f". sms.db says {attachment.total_bytes} bytes; "
                    f"the copied file is {size} bytes"
                )
            attachment.note = note
            copied += 1
    return copied, missing


def _file_kind(path: Path, mime: str) -> str:
    mime = (mime or "").lower()
    suffix = path.suffix.lower()
    if mime.startswith("image/") or suffix in {".jpg", ".jpeg", ".png", ".gif", ".heic", ".heif", ".webp", ".tif", ".tiff", ".bmp"}:
        if _looks_like_video(path) and suffix not in {".jpg", ".jpeg", ".png", ".gif", ".heic", ".heif", ".webp", ".tif", ".tiff", ".bmp"}:
            return "video"
        return "image"
    if mime.startswith("video/") or suffix in {".mov", ".mp4", ".m4v", ".avi", ".3gp"} or _looks_like_video(path):
        return "video"
    if mime.startswith("audio/") or suffix in {".caf", ".m4a", ".amr", ".mp3", ".aac", ".wav"}:
        return "audio"
    if suffix == ".pdf" or mime == "application/pdf":
        return "file"
    header = _header(path)
    if header.startswith(b"\xff\xd8\xff") or header.startswith(b"\x89PNG") or header.startswith(b"GIF8"):
        return "image"
    if header[4:12].find(b"ftyp") != -1 and any(token in header[:32] for token in (b"heic", b"heix", b"mif1", b"hevc")):
        return "image"
    return "file"


def _looks_like_video(path: Path) -> bool:
    header = _header(path)
    if b"ftyp" not in header[:32]:
        return False
    return any(token in header[:32] for token in (b"mp4", b"isom", b"qt", b"M4V", b"avc1"))


def _header(path: Path) -> bytes:
    with path.open("rb") as handle:
        return handle.read(32)


def _attachment_name(message: MessageRecord, attachment, sequence: int) -> str:
    original = attachment.transfer_name or Path(attachment.relative_path).name or "attachment"
    original = Path(original.replace("\\", "/")).name
    cleaned = _ILLEGAL.sub("_", original).strip().rstrip(".")
    if not cleaned or cleaned in {".", ".."}:
        cleaned = "attachment"
    if len(cleaned) > 80:
        suffix = Path(cleaned).suffix[-10:]
        cleaned = cleaned[:60] + suffix
    stamp = file_stamp(message.when)
    return f"{stamp}_{sequence:03d}_{cleaned}"


def _cover(session, conversation, start_text, end_text, messages, copied, missing) -> list[str]:
    info = session.info
    lines = [
        "HPi message export",
        f"Device: {info.device_name or 'Unnamed iPhone'}",
        f"Model: {info.model_label}",
        f"iOS: {info.product_version or 'unknown'}",
        f"Backup date (Eastern): {format_eastern(info.last_backup) or 'unknown'}",
        f"Backup folder: {info.path}",
        f"Backup encrypted: {'yes' if info.encrypted else 'no'}",
        f"Thread: {conversation.label}",
        f"Participants: {conversation.participants or 'unknown'}",
        f"Chat id: {conversation.guid or conversation.chat_id}",
        f"Date range: {describe_range(start_text, end_text)}",
        f"Messages in this file: {len(messages)}",
        f"Attachments copied: {copied}. Attachments missing: {missing}.",
        "Me means the owner of the backed-up iPhone. Incoming names come from the address book in that backup.",
        "An outgoing message with no read receipt was not necessarily unread. Read receipts are off unless the other person enabled them.",
        "Times are America/New_York. The CSV date_raw column is the original Apple timestamp.",
        "Pictures in this PDF are previews. The files in attachments/ are the original bytes from the backup.",
    ]
    return lines


def _log(
    *,
    session,
    conversation,
    start_text,
    end_text,
    messages,
    counts,
    copied,
    missing,
    preview_notes,
    sums_hash,
    run_at,
    output_folder: Path,
) -> str:
    info = session.info
    location = session.sms_location
    kinds: dict[str, int] = {}
    undecoded = 0
    for message in messages:
        kinds[message.kind] = kinds.get(message.kind, 0) + 1
        if any("could not be decoded" in note for note in message.parse_notes):
            undecoded += 1
    lines = [
        "HPi iMessage export log",
        "=======================",
        f"Tool version: {__version__}",
        f"Python: {sys.version.split()[0]}",
        f"Platform: {platform.platform()}",
        f"Run at (Eastern): {run_at.isoformat(timespec='seconds')}",
        "",
        "Source backup",
        f"  Path: {info.path}",
        f"  Encrypted: {'yes' if info.encrypted else 'no'}",
        f"  Device name: {info.device_name or 'unknown'}",
        f"  Model: {info.model_label}",
        f"  iOS: {info.product_version or 'unknown'}",
        f"  Phone number on the backup: {info.phone_number or 'not recorded'}",
        f"  Serial number: {info.serial_number or 'not recorded'}",
        f"  Last backup date (Eastern): {format_eastern(info.last_backup) or 'unknown'}",
        f"  Snapshot state: {info.snapshot_state or 'not recorded'}",
        f"  SHA-256 Info.plist: {info.info_plist_sha256 or 'not present'}",
        f"  SHA-256 Manifest.plist: {info.manifest_plist_sha256}",
        f"  SHA-256 Manifest.db as stored: {info.manifest_db_sha256 or 'not present'}",
    ]
    if info.encrypted:
        lines.append("  Manifest.db hash is of the encrypted file as stored, not the decrypted index.")
    if location is not None:
        lines.append(f"  sms.db domain: {location.domain}")
        lines.append(f"  sms.db relative path: {location.relative_path}")
        lines.append(f"  sms.db file id: {location.file_id}")
        lines.append(f"  SHA-256 sms.db as stored: {location.stored_sha256 or 'not hashed'}")
        if info.encrypted:
            lines.append("  sms.db hash is of the encrypted file as stored in the backup.")
    lines.append(f"  sms.db-wal applied to the working copy: {'yes' if session.wal_applied else 'no'}")
    lines.extend([
        "",
        "Thread",
        f"  Chat row id: {conversation.chat_id}",
        f"  Chat guid: {conversation.guid}",
        f"  Label: {conversation.label}",
        f"  Participants: {conversation.participants}",
        f"  Group: {'yes' if conversation.is_group else 'no'}",
        f"  Date range: {describe_range(start_text, end_text)}",
        f"  Rows in this chat in sms.db: {counts['rows_in_chat']}",
        f"  Rows outside the date range: {counts['outside_range']}",
        f"  Undated rows excluded by the date filter: {counts['undated_excluded']}",
        f"  Rows exported: {len(messages)}",
    ])
    for kind in sorted(kinds):
        lines.append(f"  Exported {kind}: {kinds[kind]}")
    lines.extend([
        f"  Attachments copied: {copied}",
        f"  Attachments missing: {missing}",
        f"  Messages whose attributedBody could not be decoded: {undecoded}",
        "",
        "Output",
        f"  Folder: {output_folder}",
        "  messages.csv is the full record, including raw Apple timestamps.",
        "  conversation.pdf is a review copy. Embedded pictures are re-encoded previews.",
        "  attachments/ holds the original bytes copied from the backup.",
        "  SHA256SUMS.txt hashes messages.csv, conversation.pdf, and every file in attachments/.",
        f"  SHA-256 of SHA256SUMS.txt: {sums_hash}",
        "  This log does not include its own hash. That hash is in export_log.sha256.",
        "  CSV cells that begin with =, +, -, or @ are prefixed with an apostrophe so Excel does not treat them as formulas.",
        "",
        "Handling",
        "  The backup folder was not modified.",
        "  Decrypted working copies were kept only in a temporary folder and removed when the backup session closed.",
        "  The backup password was not written to this export.",
        "  Me is the owner of the backed-up iPhone.",
        "  An outgoing message with no read receipt was not necessarily unread.",
        "",
        "Notes",
    ])
    if session.notes:
        for note in session.notes:
            lines.append(f"  - {note}")
    else:
        lines.append("  - None.")
    if preview_notes:
        for note in preview_notes:
            lines.append(f"  - {note}")
    lines.append("")
    return "\n".join(lines)


def _raise_empty(counts: dict[str, int]) -> None:
    if counts["rows_in_chat"] == 0:
        raise ExportError("That conversation has no messages in this backup.")
    extra = ""
    if counts["undated_excluded"]:
        extra = f" {counts['undated_excluded']} messages have no timestamp and were left out because a date range was set."
    raise ExportError(
        "No messages in that conversation fall inside the dates you entered. "
        f"{counts['outside_range']} messages are outside that range.{extra}"
    )


def _export_folder_name(label: str) -> str:
    stamp = datetime.now(EASTERN).strftime("%Y%m%d_%H%M%S")
    cleaned = _ILLEGAL.sub("", label)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().rstrip(".")
    if not cleaned:
        cleaned = "conversation"
    return f"{stamp}_{cleaned[:60]}"


def _unique_dir(path: Path) -> Path:
    if not path.exists():
        return path
    for number in range(2, 100):
        candidate = path.with_name(f"{path.name}_{number}")
        if not candidate.exists():
            return candidate
    raise ExportError(f"Could not find a free folder name next to {path}.")


def _publish(partial: Path, final: Path) -> None:
    for attempt in range(5):
        try:
            partial.rename(final)
            return
        except OSError:
            if attempt == 4:
                raise ExportError(
                    f"The export is in {partial} and could not be renamed to {final}. "
                    "Another program may have the folder open. It is complete if "
                    "export_log.sha256 is inside it."
                )
            time.sleep(0.2)


def _is_inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _report(progress, message: str) -> None:
    if progress is not None:
        progress(message)
