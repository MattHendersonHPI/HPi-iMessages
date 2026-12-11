"""Read message text out of the attributedBody blob.

From iOS 16 onward, message.text is often NULL. The wording is then in
message.attributedBody, an NSAttributedString written in Apple's old
typedstream format. That is not a property list, so plistlib cannot read it.

Around the real string the blob looks like:

    NSString  0x01 0x94 0x84 0x01  0x2B  <length>  <utf-8 bytes>

0x2B means an inline string follows. The gap before 0x2B is not fixed, so
this scans a short window instead of skipping a hardcoded number of bytes.
A length byte of 0x81 is followed by two little-endian length bytes. 0x82
is followed by four. Any other byte is itself the length.

The blob usually contains more than one NSString, because class names are
stored the same way. Known archiver class names are skipped. A string that
merely starts with the letters NS, such as a message that says "NSFW", is
kept.
"""

from __future__ import annotations

import re

# Class names that show up as their own typedstream strings and are not
# message text. Matched in full, not as a prefix.
_CLASS_NAMES = {
    "NSArray",
    "NSAttributedString",
    "NSColor",
    "NSData",
    "NSDate",
    "NSDictionary",
    "NSFont",
    "NSMutableArray",
    "NSMutableAttributedString",
    "NSMutableData",
    "NSMutableDictionary",
    "NSMutableParagraphStyle",
    "NSMutableString",
    "NSNumber",
    "NSObject",
    "NSParagraphStyle",
    "NSString",
    "NSTextAttachment",
    "NSURL",
    "NSValue",
    "streamtyped",
}

_MARKER = b"NSString"
_PRINTABLE_RUN = re.compile(r"[^\x00-\x08\x0b\x0c\x0e-\x1f]{4,}")


def message_text(column_text: object, attributed_body: object) -> tuple[str, str]:
    """Return (display text, source).

    source is "text column", "attributedBody", or "none". The object-replacement
    character U+FFFC is where an attachment sits. It has no glyph, and a PDF
    font draws it as an empty box, so it is removed. A message whose only
    character is U+FFFC is an attachment with no caption.
    """
    plain = _clean(column_text if isinstance(column_text, str) else "")
    if plain:
        return plain, "text column"
    if isinstance(attributed_body, (bytes, bytearray)) and attributed_body:
        decoded = decode_attributed_body(bytes(attributed_body))
        cleaned = _clean(decoded or "")
        if cleaned:
            return cleaned, "attributedBody"
        if decoded is None and not plain:
            # Distinguish "attachment only" from "blob we could not read".
            # An attachment-only blob still decodes, often to empty after the
            # replacement character is stripped. None means the parse failed.
            if _clean(column_text if isinstance(column_text, str) else "") == "" and (
                isinstance(column_text, str) and "\ufffc" in column_text
            ):
                return "", "none"
            return "", "undecoded"
    return "", "none"


def decode_attributed_body(blob: bytes) -> str | None:
    """Return the first real string in the blob, or None if nothing decodes.

    Never raises. One odd message must not stop an export.
    """
    if not blob:
        return None
    start = 0
    while True:
        index = blob.find(_MARKER, start)
        if index < 0:
            break
        decoded = _string_after_marker(blob, index + len(_MARKER))
        start = index + len(_MARKER)
        if decoded is None:
            continue
        if decoded in _CLASS_NAMES:
            continue
        if "\ufffd" in decoded:
            # The length landed in the wrong place and UTF-8 was replaced.
            continue
        return decoded
    fallback = _longest_printable(blob)
    if fallback and "\ufffd" not in fallback:
        return fallback
    return None


def _string_after_marker(blob: bytes, marker_end: int) -> str | None:
    window_end = min(len(blob), marker_end + 8)
    relative = blob[marker_end:window_end].find(b"\x2b")
    if relative < 0:
        return None
    pos = marker_end + relative + 1
    if pos >= len(blob):
        return None
    length_byte = blob[pos]
    pos += 1
    if length_byte == 0x81:
        if pos + 2 > len(blob):
            return None
        length = int.from_bytes(blob[pos : pos + 2], "little")
        pos += 2
    elif length_byte == 0x82:
        if pos + 4 > len(blob):
            return None
        length = int.from_bytes(blob[pos : pos + 4], "little")
        pos += 4
    else:
        length = length_byte
    if length <= 0 or pos + length > len(blob):
        return None
    try:
        return blob[pos : pos + length].decode("utf-8")
    except UnicodeDecodeError:
        return None


def _longest_printable(blob: bytes) -> str | None:
    """Last resort when the 0x2B framing is not where we expect it."""
    try:
        decoded = blob.decode("utf-8")
    except UnicodeDecodeError:
        decoded = blob.decode("utf-8", errors="ignore")
    runs = []
    for run in _PRINTABLE_RUN.findall(decoded):
        cleaned = _clean(run)
        if not cleaned or cleaned in _CLASS_NAMES:
            continue
        runs.append(cleaned)
    if not runs:
        return None
    return max(runs, key=len)


def _clean(text: str) -> str:
    return text.replace("\ufffc", "").replace("\ufffd", "").strip()
