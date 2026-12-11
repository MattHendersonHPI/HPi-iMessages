"""Window for choosing a backup, a conversation, a date range, and a folder.

Long work runs on one background thread. The encrypted-backup library keeps
its database connection on the thread that opened it, so loading and exporting
must share that thread. The password is read from the box when a job starts.
It is not written to disk.
"""

from __future__ import annotations

import queue
import threading
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
import tkinter as tk
from tkinter.scrolledtext import ScrolledText

from .backup import BackupInfo, BackupSession, backups_from_choice, default_backup_roots, discover_backups, open_backup
from .errors import ExportError
from .exporter import ExportResult, conversations_for, export_conversation
from .messages import Conversation


class _Worker:
    """One background thread for open, list, export, and close.

    The encrypted-backup library's SQLite connection cannot move between
    threads. Results are queued and applied on the Tk thread. Calling Tk
    from this thread is what makes Windows throw "main thread is not in
    main loop" in the middle of a long export.
    """

    def __init__(self) -> None:
        self._jobs: queue.Queue = queue.Queue()
        self.results: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._loop, name="hpi-export", daemon=True)
        self._thread.start()

    def submit(self, func, done) -> None:
        self._jobs.put((func, done))

    def log(self, message: str) -> None:
        """Progress from the worker. The Tk thread writes it into the status box."""
        self.results.put(("log", message))

    def _loop(self) -> None:
        while True:
            func, done = self._jobs.get()
            try:
                result = func()
            except Exception as exc:
                self.results.put(("done", done, exc, None))
            else:
                self.results.put(("done", done, None, result))


class ExporterApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("HPi iMessage Exporter")
        self.root.minsize(860, 680)
        self.worker = _Worker()
        self.backups: list[BackupInfo] = []
        self.session: BackupSession | None = None
        self.conversations: list[Conversation] = []
        self.visible: list[Conversation] = []
        self.busy = False
        self._build()
        self._set_icon()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._poll)
        self.root.after(100, self.refresh_backups)

    def _build(self) -> None:
        frame = ttk.Frame(self.root, padding=12)
        frame.grid(row=0, column=0, sticky="nsew")
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(7, weight=1)
        frame.rowconfigure(11, weight=1)

        ttk.Label(frame, text="HPi iMessage Exporter", font=("Segoe UI", 16, "bold")).grid(
            row=0, column=0, columnspan=4, sticky="w"
        )
        ttk.Label(
            frame,
            text="Reads a local iPhone backup on this PC. Nothing is uploaded. The backup password is not saved.",
        ).grid(row=1, column=0, columnspan=4, sticky="w", pady=(0, 8))

        ttk.Label(frame, text="Backup").grid(row=2, column=0, sticky="w")
        self.backup_box = ttk.Combobox(frame, state="readonly")
        self.backup_box.grid(row=2, column=1, sticky="ew", padx=6)
        self.backup_box.bind("<<ComboboxSelected>>", lambda _event: self._show_backup())
        ttk.Button(frame, text="Browse…", command=self.browse_backup).grid(row=2, column=2, padx=(0, 6))
        ttk.Button(frame, text="Refresh", command=self.refresh_backups).grid(row=2, column=3)

        self.detail = ttk.Label(frame, text="No backup selected.")
        self.detail.grid(row=3, column=0, columnspan=4, sticky="w", pady=(4, 4))

        ttk.Label(frame, text="Backup password").grid(row=4, column=0, sticky="w")
        self.password = ttk.Entry(frame, show="*")
        self.password.grid(row=4, column=1, sticky="ew", padx=6)
        ttk.Label(frame, text="Only for an encrypted backup. Not your iPhone passcode.").grid(
            row=4, column=2, columnspan=2, sticky="w"
        )

        self.load_button = ttk.Button(frame, text="Load conversations", command=self.load_conversations)
        self.load_button.grid(row=5, column=0, columnspan=4, sticky="w", pady=(8, 4))

        ttk.Label(frame, text="Find").grid(row=6, column=0, sticky="w")
        self.filter_var = tk.StringVar()
        self.filter_var.trace_add("write", lambda *_args: self._apply_filter())
        ttk.Entry(frame, textvariable=self.filter_var).grid(row=6, column=1, columnspan=3, sticky="ew", padx=6)

        list_frame = ttk.Frame(frame)
        list_frame.grid(row=7, column=0, columnspan=4, sticky="nsew", pady=6)
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(0, weight=1)
        self.conversation_list = tk.Listbox(
            list_frame, exportselection=False, selectmode="single", font=("Segoe UI", 10)
        )
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.conversation_list.yview)
        self.conversation_list.configure(yscrollcommand=scroll.set)
        self.conversation_list.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")

        ttk.Label(frame, text="From (Eastern)").grid(row=8, column=0, sticky="w", pady=(4, 0))
        self.start_date = ttk.Entry(frame, width=16)
        self.start_date.grid(row=8, column=1, sticky="w", padx=6)
        ttk.Label(frame, text="YYYY-MM-DD. Blank means no start limit. The date range is applied at export.").grid(
            row=8, column=2, columnspan=2, sticky="w"
        )
        ttk.Label(frame, text="Through (Eastern)").grid(row=9, column=0, sticky="w")
        self.end_date = ttk.Entry(frame, width=16)
        self.end_date.grid(row=9, column=1, sticky="w", padx=6)
        ttk.Label(frame, text="YYYY-MM-DD, included. Blank means through the end of the backup.").grid(
            row=9, column=2, columnspan=2, sticky="w"
        )

        ttk.Label(frame, text="Output folder").grid(row=10, column=0, sticky="w", pady=(6, 0))
        self.output = ttk.Entry(frame)
        self.output.grid(row=10, column=1, sticky="ew", padx=6, pady=(6, 0))
        ttk.Button(frame, text="Browse…", command=self.browse_output).grid(row=10, column=2, sticky="w", pady=(6, 0))

        self.export_button = ttk.Button(frame, text="Export selected conversation", command=self.export_selected)
        self.export_button.grid(row=11, column=0, columnspan=4, sticky="nw")

        self.status = ScrolledText(frame, height=8, wrap="word", state="disabled", font=("Consolas", 9))
        self.status.grid(row=12, column=0, columnspan=4, sticky="nsew", pady=(8, 0))
        frame.rowconfigure(12, weight=1)

    def _set_icon(self) -> None:
        logo = Path(__file__).resolve().parents[1] / "HPi 300.png"
        if not logo.is_file():
            return
        try:
            self._icon = tk.PhotoImage(file=str(logo))
            self.root.iconphoto(True, self._icon)
        except tk.TclError:
            pass

    def refresh_backups(self) -> None:
        self.backups = discover_backups()
        self.backup_box["values"] = [item.summary for item in self.backups]
        if self.backups:
            self.backup_box.current(0)
            self._show_backup()
            self._log(f"Found {len(self.backups)} backup(s).")
        else:
            self.backup_box.set("")
            self.detail.configure(text="No backup found yet.")
            searched = "\n".join(f"  {path}" for path in default_backup_roots())
            self._log(
                "No iPhone backup was found. Searched:\n"
                + searched
                + "\nMake a local backup with Apple Devices, or use Browse to open the device folder."
            )

    def browse_backup(self) -> None:
        selected = filedialog.askdirectory(title="Select the backup folder")
        if not selected:
            return
        try:
            found = backups_from_choice(Path(selected))
        except ExportError as exc:
            messagebox.showerror("Backup", str(exc))
            return
        known = {str(item.path).lower() for item in self.backups}
        for item in found:
            if str(item.path).lower() not in known:
                self.backups.append(item)
        self.backup_box["values"] = [item.summary for item in self.backups]
        target = str(found[0].path).lower()
        for index, item in enumerate(self.backups):
            if str(item.path).lower() == target:
                self.backup_box.current(index)
                break
        self._show_backup()

    def browse_output(self) -> None:
        selected = filedialog.askdirectory(title="Select the output folder")
        if selected:
            self.output.delete(0, "end")
            self.output.insert(0, selected)

    def load_conversations(self) -> None:
        info = self._selected_backup()
        if info is None:
            messagebox.showerror("Backup", "Select a backup first.")
            return
        if self.busy:
            return
        password = self.password.get()
        previous = self.session
        self.session = None
        self.conversations = []
        self._apply_filter()
        self._set_busy(True)
        self._log(f"Opening {info.path}")
        if info.encrypted:
            self._log("This backup is encrypted. Checking the password can take several seconds.")
        else:
            self._log("This backup is not encrypted. The password box is not used.")

        def job():
            if previous is not None:
                previous.close()
            session = open_backup(info, password, progress=self.worker.log)
            try:
                listed = conversations_for(session)
            except Exception:
                session.close()
                raise
            return session, listed

        self.worker.submit(job, lambda error, result: self._loaded(error, result, password))

    def export_selected(self) -> None:
        if self.session is None:
            messagebox.showerror("Export", "Load conversations before exporting.")
            return
        conversation = self._selected_conversation()
        if conversation is None:
            messagebox.showerror("Export", "Select a conversation.")
            return
        output = self.output.get().strip()
        if not output:
            messagebox.showerror("Export", "Choose an output folder.")
            return
        if self.busy:
            return
        start = self.start_date.get()
        end = self.end_date.get()
        session = self.session
        self._set_busy(True)
        self._log(f"Exporting {conversation.label}")

        def job():
            return export_conversation(
                session,
                conversation,
                start,
                end,
                Path(output),
                progress=self.worker.log,
            )

        self.worker.submit(job, self._exported)

    def _loaded(self, error, result, password: str) -> None:
        self._set_busy(False)
        if error is not None:
            self.session = None
            self.conversations = []
            self._apply_filter()
            self._show_error("Could not open the backup", error, password)
            return
        session, listed = result
        self.session = session
        self.conversations = listed
        self._apply_filter()
        self._log(f"Loaded {len(listed)} conversation(s).")
        for note in session.notes:
            self._log(note)

    def _exported(self, error, result: ExportResult | None) -> None:
        self._set_busy(False)
        if error is not None:
            self._show_error("Export did not finish", error, self.password.get())
            return
        assert result is not None
        self._log(f"Export folder: {result.folder}")
        self._log(f"Messages: {result.message_count}")
        self._log(f"Attachments copied: {result.attachment_copied}. Missing: {result.attachment_missing}.")
        self._log(f"Log SHA-256: {result.log_sha256}")
        for note in result.notes:
            self._log(note)
        messagebox.showinfo(
            "Export finished",
            f"{result.message_count} messages exported.\n"
            f"Attachments copied: {result.attachment_copied}. Missing: {result.attachment_missing}.\n\n"
            f"Folder:\n{result.folder}\n\n"
            f"Write this log hash into your case notes:\n{result.log_sha256}",
        )

    def _selected_backup(self) -> BackupInfo | None:
        index = self.backup_box.current()
        if index < 0 or index >= len(self.backups):
            return None
        return self.backups[index]

    def _selected_conversation(self) -> Conversation | None:
        selection = self.conversation_list.curselection()
        if not selection:
            return None
        index = selection[0]
        if index >= len(self.visible):
            return None
        return self.visible[index]

    def _show_backup(self) -> None:
        info = self._selected_backup()
        if info is None:
            self.detail.configure(text="No backup selected.")
            return
        lock = "Encrypted" if info.encrypted else "Not encrypted"
        state = info.snapshot_state or "snapshot state not recorded"
        self.detail.configure(text=f"{lock} · {state} · {info.path}")

    def _apply_filter(self) -> None:
        query = self.filter_var.get().strip().lower()
        if query:
            self.visible = [
                item for item in self.conversations
                if query in item.label.lower() or query in item.participants.lower() or query in item.guid.lower()
            ]
        else:
            self.visible = list(self.conversations)
        self.conversation_list.delete(0, "end")
        for item in self.visible:
            when = item.last_eastern or "no messages"
            count = "1 message" if item.message_count == 1 else f"{item.message_count} messages"
            group = " · group" if item.is_group else ""
            self.conversation_list.insert("end", f"{item.label}{group} · {count} · last {when}")

    def _show_error(self, title: str, error: BaseException, password: str) -> None:
        if isinstance(error, ExportError):
            text = str(error)
        else:
            text = f"{type(error).__name__}: {error}"
        if password:
            text = text.replace(password, "[password]")
        self._log(text)
        if not isinstance(error, ExportError):
            # The failure happened on the worker thread, so the traceback is
            # attached to the exception rather than to this Tk callback.
            if error.__traceback__ is not None:
                detail = "".join(traceback.format_exception(type(error), error, error.__traceback__))
            else:
                detail = traceback.format_exc()
            if password:
                detail = detail.replace(password, "[password]")
            self._log(detail)
        messagebox.showerror(title, text)

    def _log(self, message: str) -> None:
        self.status.configure(state="normal")
        self.status.insert("end", message.rstrip() + "\n")
        self.status.see("end")
        self.status.configure(state="disabled")

    def _poll(self) -> None:
        """Apply worker results on the Tk thread."""
        try:
            while True:
                item = self.worker.results.get_nowait()
                if item[0] == "log":
                    self._log(item[1])
                else:
                    _kind, done, error, result = item
                    try:
                        done(error, result)
                    except Exception:
                        self._log(traceback.format_exc())
        except queue.Empty:
            pass
        except tk.TclError:
            return
        try:
            if self.root.winfo_exists():
                self.root.after(100, self._poll)
        except tk.TclError:
            pass

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        state = "disabled" if busy else "normal"
        self.load_button.configure(state=state)
        self.export_button.configure(state=state)
        self.root.configure(cursor="watch" if busy else "")

    def _on_close(self) -> None:
        if self.busy:
            messagebox.showinfo("HPi iMessage Exporter", "Wait until the current step finishes, then close the window.")
            return
        session = self.session
        self.session = None

        def finish(_error, _result):
            self.root.destroy()

        if session is None:
            self.root.destroy()
            return
        self.worker.submit(session.close, finish)


def _dependency_error() -> str | None:
    missing = []
    for module, package in (("reportlab", "reportlab"), ("PIL", "pillow"), ("tzdata", "tzdata")):
        try:
            __import__(module)
        except ImportError:
            missing.append(package)
    if missing:
        return (
            "Install the required libraries first:\n\n"
            "pip install " + " ".join(missing)
        )
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo("America/New_York")
    except Exception:
        return "Time zone data is missing. Run: pip install tzdata"
    return None


def main() -> None:
    problem = _dependency_error()
    root = tk.Tk()
    if problem:
        messagebox.showerror("HPi iMessage Exporter", problem, parent=root)
        root.destroy()
        raise SystemExit(1)
    ExporterApp(root)
    root.mainloop()
