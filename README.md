# HPi iMessage Exporter

Local, offline export of one iMessage or SMS thread from an iPhone backup on this PC. It writes a CSV, a conversation PDF, the photo and video files, and SHA-256 hashes. Nothing is uploaded. The backup folder is not modified. iCloud backups are not read.

Use this only on a backup you are authorized to examine.

## Make the backup

1. Install **Apple Devices** from the Microsoft Store. The old iTunes app also works. iCloud backup is a different copy, and this tool cannot read it.
2. Connect the iPhone with a USB cable. Unlock it and tap Trust if the phone asks.
3. In Apple Devices, select the phone in the sidebar and open **General**.
4. Choose **Back up all of the data on your iPhone to this computer**.
5. If you want the backup encrypted, turn on **Encrypt local backup** and set a backup password. Write that password down somewhere you control. It is not your iPhone passcode, and Apple cannot recover it if you forget it. This tool asks for it when you export and does not save it.
6. Click **Back Up Now**. Leave the phone unlocked and cabled until Apple Devices says the backup finished.
7. Open **General → Manage Backups**, right-click the new backup, and choose **Archive**. An archived backup is left alone the next time you back up. Without that, the next backup replaces this one.
8. Right-click the backup and choose **Show in Explorer** if you want to confirm the folder. The usual locations are:

- `%USERPROFILE%\Apple\MobileSync\Backup` (Apple Devices, and iTunes from the Store)
- `%APPDATA%\Apple Computer\MobileSync\Backup` (classic iTunes)
- `%APPDATA%\Apple\MobileSync\Backup`

Each device is a subfolder whose name is a long hex string. That folder contains `Info.plist`, `Manifest.plist`, `Status.plist`, and `Manifest.db`.

## Does encryption change the export?

Messages and their attachments are in both kinds of local backup. Encryption wraps `Manifest.db` and the files inside the backup, including `sms.db`. An encrypted backup also stores extra categories (saved passwords, Health, Wi-Fi) that an unencrypted backup leaves out. This tool does not export those categories.

An encrypted backup is the better default if the PC is not in your exclusive control, because the message database is not readable without the backup password. Either kind exports the same message fields here. If Manifest.plist says the backup is encrypted, type the backup password in the window. If you type a password for a backup that is not encrypted, it is ignored and it is not written into the export.

## Install and run

Install Python 3.11 or newer from [python.org](https://www.python.org/downloads/windows/). On the first installer screen, check **tcl/tk** (it is on by default) and **Add python.exe to PATH**.

In this folder:

```
py -3 -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
python export_imessages.py
```

Without activating the virtual environment:

```
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python export_imessages.py
```

Double-click `export_imessages.bat` in this folder to open the window. It uses the virtual environment and does not leave a command prompt open.

`fastpbkdf2` is optional. It speeds up the first unlock of an encrypted backup. If `pip install fastpbkdf2` fails to compile, leave it out. The decryption library then uses `pycryptodome`, which is already in `requirements.txt`. The first unlock can take several seconds either way.

## What you do in the window

1. Pick the backup, or use Browse and select the device folder (or the Backup folder that contains it). Refresh searches the usual locations again.
2. If the detail line says Encrypted, type the backup password. It stays in that box. It is not written to the export or to a settings file.
3. Click **Load conversations**. Names come from the address book in the backup. A number with no matching contact stays a number.
4. Select one conversation. The Find box filters the list. It does not change which messages are exported.
5. Optionally set a date range. Dates are calendar days in Eastern time (`YYYY-MM-DD`), and the end date is included. Leave a box blank for no limit on that side. The range is applied when you export, not when the list is built.
6. Choose an output folder that is not inside the backup.
7. Click **Export selected conversation**.

When it finishes, the window shows a SHA-256 of `export_log.txt`. Write that hash into your case notes, outside the export folder. The folder cannot report a later edit of its own log.

## What the export contains

Each run creates a new folder named with the time and the conversation.

| File | What it is |
| --- | --- |
| `messages.csv` | Full record. Opens in Excel. Times are Eastern, and `date_raw` is the original Apple timestamp. Cells that start with `=`, `+`, `-`, or `@` are prefixed with an apostrophe so Excel does not treat them as formulas. The PDF has the original text. |
| `conversation.pdf` | Review copy laid out as a conversation, with timestamps. Photos are embedded as re-encoded previews. |
| `attachments/` | Original photo and video bytes from the backup. Each file name starts with the message time in Eastern time. The CSV links the file to the message. |
| `SHA256SUMS.txt` | SHA-256 of the CSV, the PDF, and every file in `attachments/`. |
| `export_log.txt` | When the export ran, which backup and thread, message counts, and the hash of `SHA256SUMS.txt`. |
| `export_log.sha256` | SHA-256 of the log only. |

`Me` is the owner of the backed-up iPhone. On an outgoing message, a blank read time means no read receipt was stored. It does not mean the other person left it unread. On an incoming message, the read time is when this iPhone showed the message as read.

Reactions, system rows, and unsent messages are included. A missing photo is noted on that message and the export continues. That happens when the attachment was never downloaded to the phone, or was deleted before the backup.

## Limits

- This is a review export of a local backup, not a full forensic image, and it is not digitally signed. Archive the backup, and record the log hash outside the folder.
- Messages that live only in iCloud, and not in this local backup, are not here.
- Videos and audio are copied into `attachments/` and are not embedded in the PDF.
- A font may not draw every emoji. The CSV has the original text.
- HEIC previews need the `pillow-heif` package from `requirements.txt`. If a preview cannot be built, the original file is still copied and the log says so.
- A forgotten backup password cannot be recovered or bypassed.
- If a run is killed mid-export, a `.partial_...` folder may remain in the output directory, and a `hpi_imessage_*` or `hpi_pdf_*` folder may remain in `%TEMP%`. A finished export has `export_log.sha256` and is not named `.partial_`.

The project includes tests that build a fake backup and never open a real one:

```
python -m unittest discover -s tests -v
```
