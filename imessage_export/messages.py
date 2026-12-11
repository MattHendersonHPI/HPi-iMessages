"""Read one conversation out of a working copy of sms.db.

sms.db does not put a conversation id on the message row. chat_message_join
connects them. A tapback is also a row in message: associated_message_type
2000-2999 adds a reaction and 3000-3999 removes one. iOS 18 added 2006 for
an arbitrary emoji and 2007 for a sticker, so the whole range is matched
rather than the six original tapbacks.

date_read does not mean the same thing in both directions. On an outgoing
message it is set only when the other person has read receipts turned on.
An empty value is not evidence the message was unread. On an incoming
message it is when this iPhone was used to read it, regardless of settings.

Reactions, system rows, and unsent messages are exported as their own rows.
Dropping them would leave a gap that a later reader cannot explain.
"""

from __future__ import annotations

import plistlib
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime

from .attributed import decode_attributed_body, message_text
from .backup import attachment_relative_path, open_readonly
from .contacts import ContactBook
from .errors import ExportError
from .timeutil import apple_to_utc, format_eastern

# Tapback base codes. 2000 and 3000 both use base 0, 2001 and 3001 use base 1.
_TAPBACKS = {
    0: "Loved",
    1: "Liked",
    2: "Disliked",
    3: "Laughed at",
    4: "Emphasized",
    5: "Questioned",
    6: "Reacted to",
    7: "Added a sticker to",
}


@dataclass
class Conversation:
    chat_id: int
    guid: str
    label: str
    participants: str
    last_eastern: str
    last_at: datetime | None
    message_count: int
    is_group: bool


@dataclass
class AttachmentRef:
    filename_on_device: str
    relative_path: str
    transfer_name: str
    mime_type: str
    total_bytes: int | None
    uti: str
    saved_as: str = ""
    local_path: str = ""
    note: str = ""


@dataclass
class MessageRecord:
    rowid: int
    guid: str
    kind: str
    when: datetime | None
    date_raw: str
    sender: str
    sender_address: str
    is_from_me: bool
    service: str
    text: str
    text_source: str
    subject: str
    delivery_status: str
    delivered_at: datetime | None
    date_delivered_raw: str
    read_status: str
    read_at: datetime | None
    date_read_raw: str
    edited: bool
    edited_at: datetime | None
    earlier_text: str
    unsent: bool
    reply_to_guid: str
    reaction_to_guid: str
    attachments: list[AttachmentRef] = field(default_factory=list)
    parse_notes: list[str] = field(default_factory=list)
    index: int = 0


def list_conversations(sms_path, contacts: ContactBook) -> list[Conversation]:
    connection = open_readonly(sms_path)
    try:
        _require_tables(connection, ("chat", "message", "chat_message_join"))
        summary = {
            row["chat_id"]: row
            for row in connection.execute(
                """
                SELECT j.chat_id AS chat_id,
                       MAX(CASE
                             WHEN m.date > 1000000000000 THEN m.date / 1000000000.0
                             WHEN m.date > 0 THEN m.date * 1.0
                             ELSE NULL
                           END) AS apple_seconds,
                       COUNT(*) AS message_count
                FROM chat_message_join AS j
                JOIN message AS m ON m.ROWID = j.message_id
                GROUP BY j.chat_id
                """
            )
        }
        chats = connection.execute(
            """
            SELECT ROWID, guid, chat_identifier, display_name, style
            FROM chat
            ORDER BY ROWID
            """
        ).fetchall()
        conversations = []
        for chat in chats:
            chat_id = int(chat["ROWID"])
            participants = _participant_labels(connection, chat_id, contacts)
            stats = summary.get(chat_id)
            apple_seconds = stats["apple_seconds"] if stats is not None else None
            count = int(stats["message_count"] or 0) if stats is not None else 0
            is_group = _is_group(chat["style"], participants)
            label = _chat_label(
                chat["display_name"],
                chat["chat_identifier"],
                participants,
                contacts,
                is_group,
            )
            last_at = apple_to_utc(int(round(apple_seconds))) if apple_seconds else None
            conversations.append(
                Conversation(
                    chat_id=chat_id,
                    guid=chat["guid"] or "",
                    label=label,
                    participants=", ".join(participants) if participants else (chat["chat_identifier"] or ""),
                    last_eastern=format_eastern(last_at),
                    last_at=last_at,
                    message_count=count,
                    is_group=is_group,
                )
            )
    finally:
        connection.close()
    conversations.sort(
        key=lambda item: item.last_at.timestamp() if item.last_at is not None else float("-inf"),
        reverse=True,
    )
    return conversations


def load_messages(
    sms_path,
    chat_id: int,
    contacts: ContactBook,
    owner_address: str,
    start,
    end,
) -> tuple[list[MessageRecord], dict[str, int]]:
    """Return messages in the date window, and counts for the export log.

    start and end are aware datetimes. end is exclusive. None leaves that
    side open. Messages with no usable timestamp are included only when no
    date filter is set, and the count of those excluded rows is returned.
    """
    connection = open_readonly(sms_path)
    try:
        _require_tables(connection, ("message", "chat_message_join"))
        columns = _columns(connection, "message")
        if "date" not in columns:
            raise ExportError("The message table has no date column, so it is not an sms.db.")
        records = _fetch_messages(connection, chat_id, columns, contacts, owner_address)
        counts = {
            "rows_in_chat": len(records),
            "outside_range": 0,
            "undated_excluded": 0,
        }
        selected = []
        filtering = start is not None or end is not None
        for record in records:
            if record.when is None:
                if filtering:
                    counts["undated_excluded"] += 1
                    continue
            else:
                if start is not None and record.when < start:
                    counts["outside_range"] += 1
                    continue
                if end is not None and record.when >= end:
                    counts["outside_range"] += 1
                    continue
            selected.append(record)
        selected.sort(key=lambda item: (item.when is None, item.when or datetime.min, item.rowid))
        for index, record in enumerate(selected, start=1):
            record.index = index
        return selected, counts
    finally:
        connection.close()


def _fetch_messages(connection, chat_id, columns, contacts, owner_address) -> list[MessageRecord]:
    selected = ["m.ROWID AS rowid", "m.guid AS guid"]
    optional = [
        "text",
        "attributedBody",
        "handle_id",
        "is_from_me",
        "date",
        "date_delivered",
        "date_read",
        "date_edited",
        "date_retracted",
        "is_delivered",
        "is_read",
        "is_sent",
        "service",
        "error",
        "cache_has_attachments",
        "associated_message_type",
        "associated_message_guid",
        "associated_message_emoji",
        "item_type",
        "subject",
        "destination_caller_id",
        "thread_originator_guid",
        "message_summary_info",
        "group_title",
    ]
    for name in optional:
        if name in columns:
            selected.append(f"m.{name} AS {name}")
    rows = connection.execute(
        f"""
        SELECT {", ".join(selected)}, h.id AS handle
        FROM message AS m
        JOIN chat_message_join AS j ON j.message_id = m.ROWID
        LEFT JOIN handle AS h ON h.ROWID = m.handle_id
        WHERE j.chat_id = ?
        ORDER BY m.ROWID
        """,
        (chat_id,),
    ).fetchall()
    # A message can be joined twice. Keep the first copy.
    unique = []
    seen = set()
    for row in rows:
        rowid = int(row["rowid"])
        if rowid in seen:
            continue
        seen.add(rowid)
        unique.append(row)
    attachments = _attachments_for_chat(connection, chat_id)
    texts = {}
    for row in unique:
        body, _source = message_text(row["text"] if "text" in row.keys() else None, _blob(row, "attributedBody"))
        texts[row["guid"] or ""] = body
    records = []
    for row in unique:
        records.append(_build_record(row, attachments.get(int(row["rowid"]), []), texts, contacts, owner_address))
    return records


def _build_record(row, attachments, texts, contacts, owner_address) -> MessageRecord:
    keys = set(row.keys())
    notes: list[str] = []
    body, source = message_text(row["text"] if "text" in keys else None, _blob(row, "attributedBody"))
    if source == "undecoded":
        notes.append("attributedBody was present but its text could not be decoded.")
    when = apple_to_utc(row["date"] if "date" in keys else None)
    if "date" in keys and row["date"] not in (None, 0, "0") and when is None:
        notes.append(f"The date value {row['date']!r} could not be converted.")
    delivered_at = apple_to_utc(row["date_delivered"] if "date_delivered" in keys else None)
    read_at = apple_to_utc(row["date_read"] if "date_read" in keys else None)
    edited_at = apple_to_utc(row["date_edited"] if "date_edited" in keys else None)
    retracted_at = apple_to_utc(row["date_retracted"] if "date_retracted" in keys else None)
    is_from_me = bool(_int(row["is_from_me"]) if "is_from_me" in keys else 0)
    handle = row["handle"] or ""
    if is_from_me:
        sender = "Me"
        sender_address = (row["destination_caller_id"] if "destination_caller_id" in keys else "") or owner_address or ""
    else:
        sender = contacts.name_for(handle) or handle or "Unknown sender"
        sender_address = handle
    reaction_type = _int(row["associated_message_type"]) if "associated_message_type" in keys else 0
    item_type = _int(row["item_type"]) if "item_type" in keys else 0
    kind = "message"
    reaction_to = ""
    if 2000 <= reaction_type <= 2999 or 3000 <= reaction_type <= 3999:
        removed = reaction_type >= 3000
        kind = "reaction_removed" if removed else "reaction"
        emoji = row["associated_message_emoji"] if "associated_message_emoji" in keys else ""
        phrase = _reaction_phrase(reaction_type, emoji or "", removed)
        reaction_to = _clean_target_guid(row["associated_message_guid"] if "associated_message_guid" in keys else "")
        quote = texts.get(reaction_to, "")
        if quote:
            snippet = quote.replace("\n", " ")
            if len(snippet) > 80:
                snippet = snippet[:77] + "..."
            phrase += f': "{snippet}"'
        body = phrase
        source = "reaction"
    elif retracted_at is not None:
        kind = "unsent"
    elif item_type not in (0,):
        kind = "system"
        if not body:
            title = row["group_title"] if "group_title" in keys else ""
            body = title or f"System event (item_type {item_type})"
            source = "system"
    unsent = retracted_at is not None
    is_reaction = kind in ("reaction", "reaction_removed")
    has_edit_history = False
    earlier = ""
    summary = row["message_summary_info"] if "message_summary_info" in keys else None
    # Reactions carry the same blob for the tapback summary. That is not an edit.
    if summary and not is_reaction:
        has_edit_history, earlier = _edit_history(summary, body)
        if (edited_at is not None or has_edit_history) and not earlier:
            notes.append("This message was edited. The earlier wording was not in message_summary_info.")
    if unsent and not body and earlier:
        notes.append("The message was unsent. The wording shown under earlier text was recovered from the edit history.")
    reply_to = ""
    if "thread_originator_guid" in keys and row["thread_originator_guid"]:
        reply_to = _clean_target_guid(row["thread_originator_guid"])
    if _int(row["cache_has_attachments"]) if "cache_has_attachments" in keys else 0:
        if not attachments:
            notes.append("sms.db says this message has an attachment, but no attachment row is linked.")
    error = _int(row["error"]) if "error" in keys else 0
    is_sent = bool(_int(row["is_sent"])) if "is_sent" in keys else False
    is_delivered = bool(_int(row["is_delivered"])) if "is_delivered" in keys else False
    is_read = bool(_int(row["is_read"])) if "is_read" in keys else False
    delivery, read_status = _status(
        is_from_me=is_from_me,
        kind=kind,
        error=error,
        unsent=unsent,
        delivered_at=delivered_at,
        is_delivered=is_delivered,
        is_sent=is_sent,
        read_at=read_at,
        is_read=is_read,
    )
    subject = ""
    if "subject" in keys and row["subject"]:
        subject = str(row["subject"]).strip()
    service = (row["service"] if "service" in keys and row["service"] else "") or ""
    return MessageRecord(
        rowid=int(row["rowid"]),
        guid=row["guid"] or "",
        kind=kind,
        when=when,
        date_raw="" if row["date"] in (None, "") else str(row["date"]) if "date" in keys else "",
        sender=sender,
        sender_address=sender_address or "",
        is_from_me=is_from_me,
        service=service,
        text=body,
        text_source=source,
        subject=subject,
        delivery_status=delivery,
        delivered_at=delivered_at,
        date_delivered_raw=_raw(row, "date_delivered"),
        read_status=read_status,
        read_at=read_at,
        date_read_raw=_raw(row, "date_read"),
        edited=edited_at is not None or has_edit_history,
        edited_at=edited_at,
        earlier_text=earlier,
        unsent=unsent,
        reply_to_guid=reply_to,
        reaction_to_guid=reaction_to,
        attachments=list(attachments),
        parse_notes=notes,
    )


def _status(
    *,
    is_from_me: bool,
    kind: str,
    error: int,
    unsent: bool,
    delivered_at,
    is_delivered: bool,
    is_sent: bool,
    read_at,
    is_read: bool,
) -> tuple[str, str]:
    if kind == "system":
        return "Not a user message", ""
    if is_from_me:
        if error:
            delivery = f"Failed (error {error})"
        elif unsent:
            delivery = "Unsent"
        elif delivered_at is not None or is_delivered:
            delivery = "Delivered"
        elif is_sent:
            delivery = "Sent"
        else:
            delivery = "Not confirmed sent"
        if read_at is not None:
            read_status = "Read receipt at " + format_eastern(read_at)
        else:
            read_status = "No read receipt. This does not mean the message was unread."
        return delivery, read_status
    if unsent:
        delivery = "Unsent by the sender"
    else:
        delivery = "Received"
    if read_at is not None:
        read_status = "Read on this iPhone at " + format_eastern(read_at)
    elif is_read:
        read_status = "Read on this iPhone. The read time was not recorded."
    else:
        read_status = "Unread on this iPhone"
    return delivery, read_status


def _reaction_phrase(type_code: int, emoji: str, removed: bool) -> str:
    base = type_code % 1000
    verb = _TAPBACKS.get(base, "Reacted to")
    if base == 6 and emoji:
        verb = f"Reacted {emoji} to"
    if removed:
        return f"Removed a reaction ({verb.lower()}) from a message"
    return f"{verb} a message"


def _clean_target_guid(value: object) -> str:
    """Reaction targets look like p:0/GUID or bp:GUID. Keep the GUID."""
    if not value:
        return ""
    text = str(value)
    if "/" in text:
        return text.split("/", 1)[1]
    if text.startswith("bp:"):
        return text[3:]
    return text


def _edit_history(blob: object, current: str) -> tuple[bool, str]:
    """Return (has edit history, superseded wording).

    message_summary_info is one binary plist with several jobs. Edit history
    is only the `ec` key: part index to a list of {d: when, t: attributedBody}.
    The other keys are not earlier text. Spam-filter results, TrustKit
    metadata, and reaction summaries (`ams`) live in this same blob, and a
    walk of every string puts them in the transcript.
    """
    parsed = _load_summary(blob)
    if not isinstance(parsed, dict) or "ec" not in parsed:
        return False, ""
    versions = _ec_versions(parsed.get("ec"))
    if not versions:
        return False, ""
    found = []
    for version in versions:
        text = _version_text(version)
        if text:
            found.append(text)
    return True, _join_earlier(found, current)


def _load_summary(blob: object):
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        return None
    raw = bytes(blob)
    if raw[:6] != b"bplist":
        return None
    try:
        return plistlib.loads(raw)
    except Exception:
        return None


def _ec_versions(ec) -> list:
    """Superseded versions, oldest first, parts in numeric order.

    Part keys are strings. A lexical sort puts "10" before "2".
    """
    versions: list = []
    if isinstance(ec, dict):
        for key in sorted(ec.keys(), key=_part_sort_key):
            _collect_versions(ec[key], versions)
    elif isinstance(ec, (list, tuple)):
        _collect_versions(ec, versions)
    return versions


def _collect_versions(value, versions: list) -> None:
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, (dict, bytes, bytearray, str)):
                versions.append(item)
    elif isinstance(value, (dict, bytes, bytearray, str)):
        versions.append(value)


def _part_sort_key(key: object) -> tuple:
    text = str(key)
    if text.isdecimal():
        return (0, int(text), "")
    return (1, 0, text)


def _version_text(version) -> str:
    if isinstance(version, dict):
        if "t" in version:
            return _text_from_edit_value(version["t"])
        if "text" in version:
            return _text_from_edit_value(version["text"])
        return ""
    return _text_from_edit_value(version)


def _text_from_edit_value(value) -> str:
    """Text of one superseded version. Anything else in the blob is ignored."""
    if isinstance(value, str):
        return value.replace("\ufffc", "").strip()
    if not isinstance(value, (bytes, bytearray)) or not value:
        return ""
    blob = bytes(value)
    if blob[:6] == b"bplist":
        try:
            inner = plistlib.loads(blob)
        except Exception:
            return ""
        if isinstance(inner, (bytes, bytearray, str)):
            return _text_from_edit_value(inner)
        return ""
    # TrustKit and spam-filter payloads are binary too. Only a typedstream
    # holds the wording. The printable-run fallback would keep their metadata.
    if b"NSString" not in blob and not blob.startswith(b"streamtyped"):
        return ""
    decoded = decode_attributed_body(blob)
    if not decoded:
        return ""
    return decoded.replace("\ufffc", "").strip()


def _join_earlier(found: list[str], current: str) -> str:
    cleaned = []
    seen = set()
    current_key = current.strip()
    for item in found:
        text = item.replace("\ufffc", "").strip()
        if not text or text == current_key or text in seen:
            continue
        seen.add(text)
        cleaned.append(text)
    return " || ".join(cleaned)


def _attachments_for_chat(connection, chat_id: int) -> dict[int, list[AttachmentRef]]:
    tables = _table_names(connection)
    if "attachment" not in tables or "message_attachment_join" not in tables:
        return {}
    columns = _columns(connection, "attachment")
    pieces = ["maj.message_id AS message_id", "a.rowid AS attachment_rowid"]
    for name in ("filename", "transfer_name", "mime_type", "total_bytes", "uti"):
        if name in columns:
            pieces.append(f"a.{name} AS {name}")
    rows = connection.execute(
        f"""
        SELECT {", ".join(pieces)}
        FROM message_attachment_join AS maj
        JOIN attachment AS a ON a.ROWID = maj.attachment_id
        JOIN chat_message_join AS j ON j.message_id = maj.message_id
        WHERE j.chat_id = ?
        ORDER BY maj.message_id, a.ROWID
        """,
        (chat_id,),
    ).fetchall()
    grouped: dict[int, list[AttachmentRef]] = {}
    for row in rows:
        keys = set(row.keys())
        filename = row["filename"] if "filename" in keys and row["filename"] else ""
        relative = attachment_relative_path(filename) if filename else ""
        total = row["total_bytes"] if "total_bytes" in keys else None
        try:
            total_bytes = int(total) if total not in (None, "") else None
        except (TypeError, ValueError):
            total_bytes = None
        ref = AttachmentRef(
            filename_on_device=filename,
            relative_path=relative,
            transfer_name=(row["transfer_name"] if "transfer_name" in keys and row["transfer_name"] else "") or "",
            mime_type=(row["mime_type"] if "mime_type" in keys and row["mime_type"] else "") or "",
            total_bytes=total_bytes,
            uti=(row["uti"] if "uti" in keys and row["uti"] else "") or "",
        )
        grouped.setdefault(int(row["message_id"]), []).append(ref)
    return grouped


def _participant_labels(connection, chat_id: int, contacts: ContactBook) -> list[str]:
    tables = _table_names(connection)
    handles: list[str] = []
    if "chat_handle_join" in tables and "handle" in tables:
        rows = connection.execute(
            """
            SELECT h.id AS id
            FROM chat_handle_join AS j
            JOIN handle AS h ON h.ROWID = j.handle_id
            WHERE j.chat_id = ?
            ORDER BY h.id
            """,
            (chat_id,),
        ).fetchall()
        handles = [row["id"] for row in rows if row["id"]]
    if not handles and "handle" in tables:
        rows = connection.execute(
            """
            SELECT DISTINCT h.id AS id
            FROM message AS m
            JOIN chat_message_join AS j ON j.message_id = m.ROWID
            JOIN handle AS h ON h.ROWID = m.handle_id
            WHERE j.chat_id = ? AND h.id IS NOT NULL AND h.id != ''
            ORDER BY h.id
            """,
            (chat_id,),
        ).fetchall()
        handles = [row["id"] for row in rows]
    labels = []
    seen = set()
    for handle in handles:
        label = contacts.name_for(handle) or handle
        if label not in seen:
            seen.add(label)
            labels.append(label)
    return labels


def _chat_label(display_name, identifier, participants, contacts, is_group: bool) -> str:
    display = (display_name or "").strip()
    if is_group:
        if display:
            return display
        if participants:
            return ", ".join(participants)
        return identifier or "Group"
    if participants:
        return participants[0]
    if identifier:
        named = contacts.name_for(identifier)
        return named or identifier
    return display or "Unknown conversation"


def _is_group(style, participants: list[str]) -> bool:
    # style 45 is a group chat in sms.db. More than one participant is too.
    try:
        style_value = int(style) if style is not None else 0
    except (TypeError, ValueError):
        style_value = 0
    return style_value == 45 or len(participants) > 1


def _require_tables(connection, names: tuple[str, ...]) -> None:
    present = _table_names(connection)
    missing = [name for name in names if name not in present]
    if missing:
        raise ExportError(
            "This sms.db is missing the "
            + ", ".join(missing)
            + " table. It does not look like an iPhone message database."
        )


def _table_names(connection) -> set[str]:
    return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _columns(connection, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def _blob(row, name: str):
    if name not in row.keys():
        return None
    return row[name]


def _raw(row, name: str) -> str:
    if name not in row.keys() or row[name] in (None, ""):
        return ""
    return str(row[name])


def _int(value) -> int:
    if value is None or value == "":
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0
