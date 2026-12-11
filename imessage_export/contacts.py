"""Turn phone numbers and emails from sms.db into contact names.

Names are not stored in sms.db. They are in the address book database at
HomeDomain Library/AddressBook/AddressBook.sqlitedb. Phone numbers are
property 3 in ABMultiValue and emails are property 4. The same schema is
what current iOS backups still use.

Matching is on digits, not on punctuation. +1 (555) 765-4321 and
+15557654321 are the same contact. The full digit string wins over a
last-10-digits match when both exist, so a short code is not glued to a
full number that happens to end the same way.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict

from .backup import open_readonly


class ContactBook:
    def __init__(self) -> None:
        self.by_phone: dict[str, set[str]] = defaultdict(set)
        self.by_email: dict[str, set[str]] = defaultdict(set)
        self.owner_name = ""
        self.note = ""

    def name_for(self, handle: str) -> str:
        if not handle:
            return ""
        if "@" in handle:
            names = self.by_email.get(handle.strip().lower(), set())
            return " / ".join(sorted(names))
        keys = phone_keys(handle)
        for key in sorted(keys, key=len, reverse=True):
            names = self.by_phone.get(key)
            if names:
                return " / ".join(sorted(names))
        return ""


def load_contacts(database_path) -> ContactBook:
    """Read names from a materialized address-book database.

    Any schema problem becomes a note and an empty book. A missing name
    must not block the message export. Numbers still export.
    """
    book = ContactBook()
    if database_path is None:
        book.note = (
            "No address book was found in this backup. Conversations are "
            "listed by phone number or email."
        )
        return book
    try:
        conn = open_readonly(database_path)
    except sqlite3.Error as exc:
        book.note = f"The address book could not be opened ({exc}). Names were left blank."
        return book
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if "ABPerson" not in tables or "ABMultiValue" not in tables:
            book.note = (
                "The address book does not have the expected ABPerson tables. "
                "Names were left blank."
            )
            return book
        rows = conn.execute(
            """
            SELECT p.First, p.Last, p.Organization, m.property, m.value
            FROM ABPerson AS p
            JOIN ABMultiValue AS m ON m.record_id = p.ROWID
            WHERE m.property IN (3, 4) AND m.value IS NOT NULL AND m.value != ''
            """
        ).fetchall()
        for row in rows:
            name = _display_name(row["First"], row["Last"], row["Organization"])
            if not name:
                continue
            value = row["value"] or ""
            if row["property"] == 4 or "@" in value:
                book.by_email[value.strip().lower()].add(name)
            else:
                for key in phone_keys(value):
                    book.by_phone[key].add(name)
        book.owner_name = _owner_name(conn)
    except sqlite3.Error as exc:
        book.note = f"The address book could not be read ({exc}). Names were left blank."
    finally:
        conn.close()
    return book


def phone_keys(value: str) -> set[str]:
    """Digit keys used to match a handle to a contact number."""
    digits = "".join(character for character in value if character.isdigit())
    if not digits:
        return set()
    keys = {digits}
    if len(digits) >= 10:
        keys.add(digits[-10:])
    if len(digits) == 11 and digits.startswith("1"):
        keys.add(digits[1:])
    return keys


def _display_name(first: object, last: object, organization: object) -> str:
    parts = [str(part).strip() for part in (first, last) if part and str(part).strip()]
    if parts:
        return " ".join(parts)
    if organization and str(organization).strip():
        return str(organization).strip()
    return ""


def _owner_name(conn: sqlite3.Connection) -> str:
    """Name on the Me card, when this backup has one. Blank if it does not."""
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    if "ABStore" not in tables:
        return ""
    try:
        row = conn.execute(
            """
            SELECT p.First, p.Last, p.Organization
            FROM ABPerson AS p
            JOIN ABStore AS s
              ON p.ROWID = s.MeIdentifier AND p.StoreID = s.ROWID
            LIMIT 1
            """
        ).fetchone()
    except sqlite3.Error:
        return ""
    if row is None:
        return ""
    return _display_name(row["First"], row["Last"], row["Organization"])
