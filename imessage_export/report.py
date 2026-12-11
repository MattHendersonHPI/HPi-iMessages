"""CSV, conversation PDF, and the hash files that travel with an export.

The CSV is the record. The PDF is a review copy: images in it are re-encoded
so they can be drawn, and a font may not contain every emoji. The files in
attachments/ are the bytes taken from the backup. SHA256SUMS.txt covers the
CSV, the PDF, and those attachments. export_log.sha256 is the hash of the log,
written after the log, so the log can name every other hash without including
its own.
"""

from __future__ import annotations

import csv
import tempfile
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import (
    Image,
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from .backup import sha256_file
from .messages import MessageRecord
from .timeutil import format_eastern, format_utc

CSV_COLUMNS = [
    "index",
    "message_rowid",
    "message_guid",
    "kind",
    "timestamp_eastern",
    "timestamp_utc",
    "date_raw",
    "sender",
    "sender_address",
    "is_from_me",
    "service",
    "text",
    "text_source",
    "subject",
    "delivery_status",
    "delivered_at_eastern",
    "date_delivered_raw",
    "read_status",
    "read_at_eastern",
    "date_read_raw",
    "edited",
    "edited_at_eastern",
    "earlier_text",
    "unsent",
    "reply_to_guid",
    "reaction_to_guid",
    "attachment_files",
    "attachment_notes",
    "parse_notes",
]

_INCOMING = colors.HexColor("#F2F2F2")
_OUTGOING = colors.HexColor("#D6EAF8")
_REACTION = colors.HexColor("#FFF4D6")
_SYSTEM = colors.HexColor("#EEEEEE")
_MUTED = colors.HexColor("#555555")


def write_csv(path: Path, messages: list[MessageRecord]) -> None:
    """UTF-8 with a BOM so Excel on Windows opens the text correctly.

    A cell that starts with =, +, -, or @ is prefixed with an apostrophe.
    Excel would otherwise treat it as a formula. The apostrophe is only in
    the CSV. The PDF uses the original text.
    """
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(CSV_COLUMNS)
        for message in messages:
            writer.writerow([_excel_safe(value) for value in _csv_values(message)])


def build_pdf(path: Path, messages: list[MessageRecord], cover_lines: list[str], header: str) -> list[str]:
    """Write the conversation PDF. Returns notes about previews that failed.

    Image previews are temporary JPEG files. reportlab reads them while the
    document is built, and they are deleted after that. The attachment files
    in the export folder are not rewritten.
    """
    font, bold, unicode_font = _register_fonts()
    styles = _styles(font, bold)
    notes: list[str] = []
    preview_dir = tempfile.TemporaryDirectory(prefix="hpi_pdf_")
    try:
        story = []
        for line in cover_lines:
            style = styles["cover_title"] if line.startswith("HPi ") else styles["cover"]
            story.append(Paragraph(_xml(line), style))
        if not unicode_font:
            story.append(Paragraph(
                _xml("The usual Windows font was not found. Some characters in the PDF may be replaced. The CSV has the original text."),
                styles["note"],
            ))
        story.append(Spacer(1, 12))
        for message in messages:
            story.append(_bubble(message, styles, Path(preview_dir.name), notes, unicode_font))
            story.append(Spacer(1, 8))
        document = SimpleDocTemplate(
            str(path),
            pagesize=letter,
            leftMargin=0.7 * inch,
            rightMargin=0.7 * inch,
            topMargin=0.7 * inch,
            bottomMargin=0.65 * inch,
            title="iMessage export",
            author="HPi iMessage Exporter",
        )
        document.build(story, onFirstPage=_page(header), onLaterPages=_page(header))
    finally:
        preview_dir.cleanup()
    return notes


def write_sha256_sums(folder: Path, files: list[Path]) -> str:
    """Write SHA256SUMS.txt and return the hash of that file."""
    lines = []
    ordered = sorted(files, key=lambda item: item.relative_to(folder).as_posix())
    for file_path in ordered:
        relative = file_path.relative_to(folder).as_posix()
        lines.append(f"{sha256_file(file_path)}  {relative}")
    text = "\n".join(lines) + "\n"
    target = folder / "SHA256SUMS.txt"
    target.write_text(text, encoding="utf-8", newline="\n")
    return sha256_file(target)


def write_log(folder: Path, body: str) -> str:
    """Write export_log.txt and export_log.sha256. Return the log hash."""
    log_path = folder / "export_log.txt"
    log_path.write_text(body if body.endswith("\n") else body + "\n", encoding="utf-8", newline="\n")
    digest = sha256_file(log_path)
    (folder / "export_log.sha256").write_text(
        f"{digest}  export_log.txt\n",
        encoding="utf-8",
        newline="\n",
    )
    return digest


def _csv_values(message: MessageRecord) -> list[object]:
    files = [item.saved_as for item in message.attachments if item.saved_as]
    notes = [item.note for item in message.attachments if item.note]
    return [
        message.index,
        message.rowid,
        message.guid,
        message.kind,
        format_eastern(message.when),
        format_utc(message.when),
        message.date_raw,
        message.sender,
        message.sender_address,
        "yes" if message.is_from_me else "no",
        message.service,
        message.text,
        message.text_source,
        message.subject,
        message.delivery_status,
        format_eastern(message.delivered_at),
        message.date_delivered_raw,
        message.read_status,
        format_eastern(message.read_at),
        message.date_read_raw,
        "yes" if message.edited else "no",
        format_eastern(message.edited_at),
        message.earlier_text,
        "yes" if message.unsent else "no",
        message.reply_to_guid,
        message.reaction_to_guid,
        " | ".join(files),
        " | ".join(notes),
        " | ".join(message.parse_notes),
    ]


def _excel_safe(value: object) -> str:
    text = "" if value is None else str(value)
    if text.startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def _bubble(message, styles, preview_dir: Path, notes, unicode_font: bool):
    if message.kind == "reaction" or message.kind == "reaction_removed":
        background = _REACTION
    elif message.kind == "system":
        background = _SYSTEM
    elif message.is_from_me:
        background = _OUTGOING
    else:
        background = _INCOMING
    flowables = []
    flowables.extend(_paragraphs(message.sender, styles["sender"]))
    meta = f"#{message.index}  ·  {format_eastern(message.when) or 'no timestamp'}"
    if message.service:
        meta += f"  ·  {message.service}"
    if message.delivery_status:
        meta += f"  ·  {message.delivery_status}"
    flowables.extend(_paragraphs(meta, styles["meta"]))
    if message.read_status:
        flowables.extend(_paragraphs(message.read_status, styles["meta"]))
    if message.subject:
        flowables.extend(_paragraphs(f"Subject: {message.subject}", styles["body"]))
    if message.reply_to_guid:
        flowables.extend(_paragraphs(f"Reply to {message.reply_to_guid}", styles["note"]))
    body = message.text if unicode_font else _win_ansi(message.text)
    if body:
        flowables.extend(_paragraphs(body, styles["body"]))
    elif not message.attachments:
        flowables.append(Paragraph("[No text in this message]", styles["note"]))
    if message.edited:
        edited = "Edited"
        if message.edited_at is not None:
            edited += " " + format_eastern(message.edited_at)
        if message.earlier_text:
            earlier = message.earlier_text if unicode_font else _win_ansi(message.earlier_text)
            edited += ". Earlier text: " + earlier
        flowables.extend(_paragraphs(edited, styles["note"]))
    for attachment in message.attachments:
        flowables.extend(_attachment_flowables(attachment, styles, preview_dir, notes))
    for note in message.parse_notes:
        flowables.extend(_paragraphs(note, styles["note"]))
    # One row per line. A single row taller than the frame cannot be split,
    # and reportlab then stops the export with LayoutError.
    on_right = message.is_from_me and message.kind == "message"
    table = _aligned_table(flowables, background, on_right)
    if _stays_together(message):
        return KeepTogether(table)
    return table


def _aligned_table(flowables, background, on_right: bool):
    """Bubble on the right for outgoing messages, on the left otherwise.

    Each flowable is its own row so a long message continues on the next page.
    """
    if on_right:
        data = [["", item] for item in flowables]
        widths = [1.4 * inch, 4.7 * inch]
        column = 1
    else:
        data = [[item, ""] for item in flowables]
        widths = [4.7 * inch, 1.4 * inch]
        column = 0
    gutter = 1 - column
    table = Table(data, colWidths=widths, splitByRow=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (column, 0), (column, -1), background),
        ("LEFTPADDING", (column, 0), (column, -1), 8),
        ("RIGHTPADDING", (column, 0), (column, -1), 8),
        ("TOPPADDING", (column, 0), (column, -1), 2),
        ("BOTTOMPADDING", (column, 0), (column, -1), 2),
        ("LEFTPADDING", (gutter, 0), (gutter, -1), 0),
        ("RIGHTPADDING", (gutter, 0), (gutter, -1), 0),
        ("TOPPADDING", (gutter, 0), (gutter, -1), 0),
        ("BOTTOMPADDING", (gutter, 0), (gutter, -1), 0),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (column, 0), (column, 0), 6),
        ("BOTTOMPADDING", (column, -1), (column, -1), 6),
    ]))
    return table


def _stays_together(message) -> bool:
    """Short bubbles stay on one page. A long one must be allowed to split."""
    if _has_embeddable(message):
        return False
    blob = "\n".join([message.text, message.earlier_text, message.subject, *message.parse_notes])
    if len(blob) >= 700:
        return False
    if blob.count("\n") > 20:
        return False
    return True


def _paragraphs(text: str, style) -> list:
    return [Paragraph(_xml(piece), style) for piece in _chunks(text)]


def _attachment_flowables(attachment, styles, preview_dir: Path, notes) -> list:
    label = attachment.transfer_name or Path(attachment.relative_path).name or "attachment"
    if not attachment.saved_as:
        detail = f" {attachment.note}" if attachment.note else ""
        return [Paragraph(_xml(f"[Attachment missing: {label}.{detail}]"), styles["note"])]
    flowables = []
    if attachment.note.startswith("image") and attachment.local_path:
        already = sum(1 for _path in preview_dir.glob("preview_*.jpg"))
        preview = _preview(Path(attachment.local_path), preview_dir, len(notes) + already)
        if preview is not None:
            flowables.append(preview)
        else:
            notes.append(f"No PDF preview for {attachment.saved_as}. The original file was still copied.")
            flowables.append(Paragraph(_xml(f"[No preview for {label}. The original file was copied.]"), styles["note"]))
    kind_line = attachment.note or "File copied."
    flowables.append(Paragraph(_xml(f"{kind_line} Original file: {attachment.saved_as}"), styles["note"]))
    return flowables


def _has_embeddable(message: MessageRecord) -> bool:
    return any(item.note.startswith("image") for item in message.attachments)


def _preview(saved: Path, preview_dir: Path, number: int):
    """JPEG preview sized to fit a letter page. None if the file will not decode.

    The preview is a temp file. reportlab reads it during doc.build, and the
    caller deletes the temp folder after that. The attachment in the export
    folder is not changed.
    """
    _ensure_heif()
    try:
        from PIL import Image as PilImage
    except ImportError:
        return None
    try:
        with PilImage.open(saved) as image:
            frame = image.convert("RGB")
            frame.thumbnail((1600, 1600))
            width, height = frame.size
            if width < 1 or height < 1:
                return None
            preview_path = preview_dir / f"preview_{number}.jpg"
            frame.save(preview_path, format="JPEG", quality=85)
    except Exception:
        return None
    max_width = 4.4 * inch
    max_height = 4.5 * inch
    scale = min(max_width / width, max_height / height, 1)
    return Image(str(preview_path), width=width * scale, height=height * scale)


_heif_ready = False


def _ensure_heif() -> bool:
    global _heif_ready
    if _heif_ready:
        return True
    try:
        from pillow_heif import register_heif_opener

        register_heif_opener()
        _heif_ready = True
        return True
    except Exception:
        return False


def _register_fonts() -> tuple[str, str, bool]:
    """Prefer Segoe UI, which covers the text in a normal message export."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    registered = set(pdfmetrics.getRegisteredFontNames())
    regular = Path(r"C:\Windows\Fonts\segoeui.ttf")
    bold = Path(r"C:\Windows\Fonts\segoeuib.ttf")
    if regular.is_file():
        if "Segoe" not in registered:
            pdfmetrics.registerFont(TTFont("Segoe", str(regular)))
        if bold.is_file():
            if "SegoeBold" not in registered:
                pdfmetrics.registerFont(TTFont("SegoeBold", str(bold)))
            return "Segoe", "SegoeBold", True
        return "Segoe", "Segoe", True
    return "Helvetica", "Helvetica-Bold", False


def _styles(font: str, bold: str) -> dict[str, ParagraphStyle]:
    return {
        "cover_title": ParagraphStyle(
            "CoverTitle", fontName=bold, fontSize=14, leading=18, textColor=colors.black, alignment=TA_LEFT, spaceAfter=6,
        ),
        "cover": ParagraphStyle(
            "Cover", fontName=font, fontSize=9, leading=12, textColor=colors.black, alignment=TA_LEFT,
        ),
        "sender": ParagraphStyle(
            "Sender", fontName=bold, fontSize=10.5, leading=13, textColor=colors.black,
        ),
        "meta": ParagraphStyle(
            "Meta", fontName=font, fontSize=8, leading=10, textColor=_MUTED,
        ),
        "body": ParagraphStyle(
            "Body", fontName=font, fontSize=10.5, leading=14, textColor=colors.black, wordWrap="CJK",
        ),
        "note": ParagraphStyle(
            "Note", fontName=font, fontSize=8, leading=10, textColor=_MUTED,
        ),
    }


def _page(header: str):
    def draw(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(_MUTED)
        canvas.drawString(0.7 * inch, letter[1] - 0.42 * inch, header[:110])
        canvas.drawString(0.7 * inch, 0.38 * inch, "Review copy. Original attachment bytes and hashes are in this folder.")
        canvas.drawRightString(letter[0] - 0.7 * inch, 0.38 * inch, f"Page {doc.page}")
        canvas.restoreState()

    return draw


def _chunks(text: str, size: int = 1400, max_lines: int = 30) -> list[str]:
    """Pieces short enough that one table row fits in a letter-page frame.

    A wrapping paragraph of `size` characters stays under the frame height.
    A run of short lines can be under `size` and still be taller than the
    page, so `max_lines` caps that too.
    """
    if text == "":
        return [""]
    pieces = []
    start = 0
    length = len(text)
    while start < length:
        end = min(start + size, length)
        breaks = 0
        scan = start
        while scan < end:
            newline_at = text.find("\n", scan, end)
            if newline_at < 0:
                break
            breaks += 1
            if breaks >= max_lines:
                end = newline_at + 1
                break
            scan = newline_at + 1
        if end <= start:
            end = min(start + 1, length)
        pieces.append(text[start:end])
        start = end
    return pieces


def _xml(text: str) -> str:
    from xml.sax.saxutils import escape

    return escape(text).replace("\n", "<br/>")


def _win_ansi(text: str) -> str:
    return text.encode("cp1252", errors="replace").decode("cp1252")
