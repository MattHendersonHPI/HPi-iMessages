# HPi iMessage Exporter

A Windows program that reads one conversation from an iPhone backup already saved on your computer. It writes a spreadsheet, a PDF laid out like the thread, the original photos and videos, and a set of file hashes.

The program does not upload the messages. It does not open iCloud. It does not change the backup.

Use it only on a backup you are allowed to read. The [license](LICENSE) lets people run and share the program. It does not give anyone permission to open a backup, a phone, or a conversation they are not allowed to read.

![The HPi iMessage Exporter window](<HPi iMessage Screenshot.png>)

## Download the program

You do not need a GitHub account.

1. Open this page in a web browser: [github.com/MattHendersonHPI/HPi-iMessages](https://github.com/MattHendersonHPI/HPi-iMessages)
2. Click the green **Code** button.
3. Click **Download ZIP**.
4. Open your Downloads folder. Right-click the zip file and choose **Extract All**, then click **Extract**.
5. Open the new folder. Its name ends with `-main`.

That folder is the program. Put it somewhere you can find again, such as Documents. Leave the files inside it where they are.

## Install it once

The window needs Python, which is free. You install Python once, then set up this folder once. After that, you open the program by double-clicking a file.

1. Go to [python.org/downloads/windows](https://www.python.org/downloads/windows/).
2. Download the latest Python 3 installer. Python 3.11 or newer is required.
3. Run the installer.
4. On the first screen, check **Add python.exe to PATH**. Leave **tcl/tk and IDLE** checked. The window needs it.
5. Click **Install Now** and wait until it finishes.

Then set up the program:

1. Open the unzipped folder in File Explorer.
2. Click the address bar at the top of that window, type `cmd`, and press Enter. A command window opens, already in the right folder.
3. Copy the next line, right-click inside the command window to paste it, and press Enter:

```
py -3 -m venv .venv
```

4. When that line finishes, paste this line and press Enter. It downloads the libraries the program needs and can take a minute:

```
.venv\Scripts\python -m pip install -r requirements.txt
```

5. Close the command window.

From then on, double-click `export_imessages.bat` in that folder. It opens the window and does not leave a command prompt on screen.

If the command window says that `py` is not recognized, Python was installed without **Add python.exe to PATH**. Run the Python installer again, choose **Modify**, turn that option on, and repeat the two lines above.

`fastpbkdf2` is optional. It speeds up the first unlock of an encrypted backup. If `pip install fastpbkdf2` fails, leave it out. The program still works. The first unlock of an encrypted backup can take several seconds either way.

## Make the iPhone backup

This program reads a backup stored on the PC by Apple Devices or iTunes. A backup that exists only in iCloud is a different copy, and this program cannot read it.

1. Install **Apple Devices** from the Microsoft Store. The older iTunes app also works.
2. Connect the iPhone with a USB cable. Unlock it and tap Trust if the phone asks.
3. In Apple Devices, select the phone in the sidebar and open **General**.
4. Choose **Back up all of the data on your iPhone to this computer**.
5. If you want the backup encrypted, turn on **Encrypt local backup** and set a backup password. Write that password down somewhere you control. It is not the iPhone passcode, and Apple cannot recover it if you forget it. This program asks for it when you export and does not save it.
6. Click **Back Up Now**. Leave the phone unlocked and cabled until Apple Devices says the backup finished.
7. Open **General → Manage Backups**, right-click the new backup, and choose **Archive**. An archived backup is left alone the next time you back up. Without that, the next backup replaces this one.
8. Right-click the backup and choose **Show in Explorer** if you want to see the folder. The usual locations are:

- `%USERPROFILE%\Apple\MobileSync\Backup` (Apple Devices, and iTunes from the Store)
- `%APPDATA%\Apple Computer\MobileSync\Backup` (classic iTunes)
- `%APPDATA%\Apple\MobileSync\Backup`

Each phone is a subfolder whose name is a long string of letters and numbers. That folder contains `Info.plist`, `Manifest.plist`, `Status.plist`, and `Manifest.db`.

An encrypted backup and an unencrypted backup both contain the messages and their attachments. Encryption wraps those files so they cannot be read without the backup password. An encrypted backup is the better choice when other people can use the PC. Either kind exports the same message fields here. If the window says the backup is encrypted, type the backup password. If you type a password for a backup that is not encrypted, the program ignores it and does not write it into the export.

## Use the window

1. Double-click `export_imessages.bat`.
2. The backup list fills in by itself. If the phone you want is missing, click **Browse** and select that phone's folder, or the Backup folder that contains it. **Refresh** searches the usual locations again.
3. If the line under the list says the backup is encrypted, type the backup password. The box is the password you set for Encrypt Local Backup, not the iPhone passcode. It stays in that box for this session. It is not written to the export or to a settings file.
4. Click **Load conversations**. Names come from the address book in the backup. A number with no matching contact stays a number.
5. Click one conversation. The **Find** box only filters the list. It does not change which messages are exported.
6. Dates are optional. Use `YYYY-MM-DD`, which is year, month, and day, in Eastern time. The end date is included. Leave a box blank for no limit on that side. The dates are applied when you export.
7. Choose an output folder that is not inside the backup.
8. Click **Export selected conversation**.

When it finishes, the window shows a SHA-256 hash of `export_log.txt`. Write that hash into your notes, outside the export folder. The folder cannot report a later edit of its own log.

## What the export contains

Each run creates a new folder named with the time and the conversation.

| File | What it is |
| --- | --- |
| `messages.csv` | The full record. Opens in Excel. Times are Eastern, and `date_raw` is the original Apple timestamp. A cell that starts with `=`, `+`, `-`, or `@` is prefixed with an apostrophe so Excel does not treat it as a formula. The PDF has the original text. |
| `conversation.pdf` | A review copy laid out as a conversation, with timestamps. Photos are embedded as re-encoded previews. A long message continues on the next page. |
| `attachments/` | The original photo and video bytes from the backup. Each file name starts with the message time in Eastern time. The spreadsheet links the file to the message. |
| `SHA256SUMS.txt` | The SHA-256 hash of the spreadsheet, the PDF, and every file in `attachments/`. |
| `export_log.txt` | When the export ran, which backup and thread, the message counts, and the hash of `SHA256SUMS.txt`. |
| `export_log.sha256` | The SHA-256 hash of the log only. |

`Me` is the owner of the backed-up iPhone. On an outgoing message, a blank read time means no read receipt was stored. It does not mean the other person left it unread. On an incoming message, the read time is when this iPhone showed the message as read.

Reactions, system rows, and unsent messages are included. A missing photo is noted on that message and the export continues. That happens when the attachment was never downloaded to the phone, or was deleted before the backup.

## Limits

- This is a review export of a local backup, not a full forensic image, and it is not digitally signed. Archive the backup, and record the log hash outside the folder.
- Messages that live only in iCloud, and not in this local backup, are not here.
- Videos and audio are copied into `attachments/` and are not embedded in the PDF.
- A font may not draw every emoji. The spreadsheet has the original text.
- HEIC photo previews need the `pillow-heif` package, which is installed with the other libraries. If a preview cannot be built, the original file is still copied and the log says so.
- A forgotten backup password cannot be recovered or bypassed.
- If a run is stopped in the middle, a `.partial_...` folder may remain in the output directory, and a `hpi_imessage_*` or `hpi_pdf_*` folder may remain in `%TEMP%`. A finished export has `export_log.sha256` and is not named `.partial_`.

## License and responsibility

The program is released under the MIT License. The full text is in [LICENSE](LICENSE). Copyright 2026 Matt Henderson.

You may download, use, and share the program. If you share it, keep the copyright notice and the license with it.

The program is provided as is. There is no warranty that an export is complete, accurate, or fit for a court, a client, or any other purpose. The author is not liable for damage or claims that come from using it.

A few things the license does not change:

- You are responsible for having the legal right to read the backup and everything in it. The license is not permission to bypass a password, to open someone else's phone, or to read messages you are not allowed to read.
- An export can omit messages that exist only in iCloud, attachments that were never on the phone, and text a font cannot draw. It is a review copy of one local backup, not a certified forensic image.
- The name HPi, the HPi logo, and the way the program is branded are not licensed for someone else to offer this as their own service.
- iMessage is Apple's name, used here to describe what the program reads. This program is not made by, or affiliated with, Apple.
- The libraries installed with the program stay under their own licenses.

This is not legal advice. If you will rely on an export in a case, or you run this for a client, have your own engagement terms and a lawyer review them.

## If you already use Git

```
git clone https://github.com/MattHendersonHPI/HPi-iMessages.git
cd HPi-iMessages
py -3 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python export_imessages.py
```

The tests build a fake backup and never open a real one:

```
.venv\Scripts\python -m unittest discover -s tests -v
```
