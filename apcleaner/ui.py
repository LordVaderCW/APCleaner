"""Beginner-friendly Tk interface. All filesystem work stays off the UI thread."""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import traceback

from . import __version__, registry, windows
from .core import (Cancelled, Folder, Manager, SafetyError, Scan, Store,
                   can_discard, format_size, manifest_size, plain_path, recovery_size, roots_for, scan_roots)

BG = "#f3f5f9"
INK = "#18243b"
MUTED = "#62718a"
BLUE = "#245ce0"
NAVY = "#13223e"


class SelectionDialog(tk.Toplevel):
    def __init__(self, parent, title, explanation, rows, headers, on_accept, button="Continue"):
        super().__init__(parent)
        self.title(title)
        self.geometry("1020x570")
        self.minsize(750, 450)
        self.configure(bg=BG)
        self.transient(parent)
        self.grab_set()
        self.rows = rows
        self.selected = set(range(len(rows)))
        self.on_accept = on_accept
        ttk.Label(self, text=title, style="Title.TLabel").pack(anchor="w", padx=24, pady=(22, 8))
        ttk.Label(self, text=explanation, wraplength=950).pack(anchor="w", padx=24, pady=(0, 14))
        frame = ttk.Frame(self)
        frame.pack(fill="both", expand=True, padx=24)
        self.tree = ttk.Treeview(frame, columns=["use", *headers], show="headings", selectmode="browse")
        self.tree.heading("use", text="Use")
        self.tree.column("use", width=48, stretch=False)
        for header in headers:
            self.tree.heading(header, text=header)
            self.tree.column(header, width=250, minwidth=160)
        for index, row in enumerate(rows):
            self.tree.insert("", "end", iid=str(index), values=("✓", *row))
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.tree.bind("<ButtonRelease-1>", self.toggle)
        self.tree.bind("<space>", self.toggle)
        self.detail = tk.Text(self, height=4, wrap="word", font=("Segoe UI", 10), relief="flat", bg="white", fg=INK)
        self.detail.pack(fill="x", padx=24, pady=10)
        self.detail.insert("1.0", "Click a row to include or exclude it and see its full details.")
        self.detail.configure(state="disabled")
        controls = ttk.Frame(self)
        controls.pack(fill="x", padx=24, pady=(0, 20))
        ttk.Button(controls, text="Select all", command=lambda: self.set_all(True)).pack(side="left")
        ttk.Button(controls, text="Select none", command=lambda: self.set_all(False)).pack(side="left", padx=8)
        ttk.Button(controls, text=button, style="Primary.TButton", command=self.accept).pack(side="right")
        ttk.Button(controls, text="Cancel", command=self.destroy).pack(side="right", padx=8)

    def toggle(self, event):
        item = self.tree.identify_row(event.y) if event.keysym != "space" else self.tree.focus()
        if not item:
            return
        index = int(item)
        if index in self.selected:
            self.selected.remove(index)
        else:
            self.selected.add(index)
        self.tree.set(item, "use", "✓" if index in self.selected else "")
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.insert("1.0", "\n".join(str(value) for value in self.rows[index]))
        self.detail.configure(state="disabled")

    def set_all(self, selected):
        self.selected = set(range(len(self.rows))) if selected else set()
        for index in range(len(self.rows)):
            self.tree.set(str(index), "use", "✓" if selected else "")

    def accept(self):
        selected = sorted(self.selected)
        self.destroy()
        self.on_accept(selected)


class RelocationDialog(tk.Toplevel):
    """Explicit policy and deletion preview for one exact app destination."""
    def __init__(self, parent, plan, on_accept):
        super().__init__(parent)
        self.title("Review destination")
        self.geometry("790x690")
        self.minsize(720, 660)
        self.configure(bg=BG)
        self.transient(parent)
        self.grab_set()
        self.plan, self.on_accept = plan, on_accept
        existing = plan["target_manifest"]
        self.mode = tk.StringVar(value="merge" if existing is not None else "new")
        self.confirm_name = tk.StringVar()
        # Keep the actions visible even with long file names or large display text.
        controls = ttk.Frame(self)
        controls.pack(side="bottom", fill="x", padx=24, pady=18)
        area = ttk.Frame(self)
        area.pack(fill="both", expand=True)
        canvas = tk.Canvas(area, bg=BG, highlightthickness=0)
        scroll = ttk.Scrollbar(area, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        body = ttk.Frame(canvas)
        window = canvas.create_window(0, 0, window=body, anchor="nw")
        body.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
        def resize(event):
            canvas.itemconfigure(window, width=event.width)
            for child in body.winfo_children():
                if isinstance(child, ttk.Label):
                    child.configure(wraplength=max(200, event.width - 90))
        canvas.bind("<Configure>", resize)
        self.bind("<MouseWheel>", lambda event: canvas.yview_scroll(-int(event.delta / 120), "units"))
        ttk.Label(body, text="Choose how to copy", style="Title.TLabel").pack(anchor="w", padx=24, pady=(20, 8))
        ttk.Label(body, text=f"From: {plan['source']}\nTo: {plan['target']}", wraplength=730).pack(anchor="w", padx=24)
        ttk.Label(body, text=f"Original: {format_size(manifest_size(plan['source_manifest']))}   ·   "
                  f"Destination: {format_size(manifest_size(existing or {}))}   ·   "
                  f"Conflicts: {len(plan['conflicts'])}", wraplength=730).pack(anchor="w", padx=24, pady=12)
        if existing is not None:
            for value, title, detail in [
                ("merge", "Merge / resume copy", "Reuse matching files, copy missing files, and keep destination-only files. Different files stop the merge."),
                ("overwrite", "Replace conflicting files", "Use the original AppData version for conflicts. Keep destination-only files unless a file replaces their containing folder."),
                ("restart", "Clear this destination and start again", "Delete all contents of this app's destination folder, then copy the original again. Other apps are not cleared.")]:
                ttk.Radiobutton(body, text=title, variable=self.mode, value=value).pack(anchor="w", padx=24, pady=(10, 3))
                ttk.Label(body, text=detail, wraplength=700, style="Subtitle.TLabel").pack(anchor="w", padx=44)
        else:
            ttk.Label(body, text="A new destination folder will be created.").pack(anchor="w", padx=24, pady=12)
        self.summary = tk.StringVar()
        ttk.Label(body, textvariable=self.summary, wraplength=730).pack(anchor="w", padx=24, pady=12)
        ttk.Label(body, text="If destination files will be deleted, type the app folder name to confirm:", wraplength=730).pack(anchor="w", padx=24)
        self.entry = ttk.Entry(body, textvariable=self.confirm_name)
        self.entry.pack(fill="x", padx=24, pady=(6, 10))
        note = "Copied files use destination permissions. The original is removed only after verification; no original backup is kept."
        if plan["protected_mode"]:
            note += " Protected mode: close apps and background processes first. Locked, changing or unsupported files stop the move. TEMP/TMP paths keep working through the folder link."
        ttk.Label(body, text=note, wraplength=730, style="Subtitle.TLabel").pack(anchor="w", padx=24, pady=6)
        self.continue_button = ttk.Button(controls, text="Review registry references…", style="Primary.TButton", command=self.accept)
        self.continue_button.pack(side="right")
        ttk.Button(controls, text="Cancel", command=self.destroy).pack(side="right", padx=8)
        self.mode.trace_add("write", lambda *_: self.refresh())
        self.confirm_name.trace_add("write", lambda *_: self.refresh())
        self.refresh()

    def refresh(self):
        try:
            _, removed = Manager.destination_changes(self.plan, self.mode.get())
        except SafetyError:
            self.summary.set("Merge cannot continue because files differ. Choose Replace conflicting files or Clear and restart.\n" +
                             "Conflicts include: " + ", ".join(self.plan["conflicts"][:3]))
            self.continue_button.configure(state="disabled")
            self.entry.configure(state="disabled")
            return
        existing = self.plan["target_manifest"] or {}
        size = sum(existing[key].get("size", 0) for key in removed)
        self.summary.set(f"{len(removed)} destination items ({format_size(size)}) will be permanently deleted without a backup.\n" +
                         (f"Type {Path(self.plan['source']).name} below to enable Continue." if removed else "No existing destination items will be deleted."))
        self.entry.configure(state="normal" if removed else "disabled")
        confirmed = not removed or self.confirm_name.get() == Path(self.plan["source"]).name
        self.continue_button.configure(state="normal" if confirmed else "disabled")

    def accept(self):
        if str(self.continue_button.cget("state")) == "disabled":
            return
        mode = self.mode.get()
        self.destroy()
        self.on_accept(mode)


class App(tk.Tk):
    def __init__(self, profile: Path, store: Store, lock, *, demo: bool = False):
        super().__init__()
        self.profile, self.store, self.lock, self.demo = profile, store, lock, demo
        self.title("APCleaner · App data, under control" + (" · DEMO" if demo else ""))
        self.geometry("1190x790")
        self.minsize(1000, 680)
        self.configure(bg=BG)
        self.events = queue.Queue()
        self.busy = False
        self.cancel = threading.Event()
        self.scan_result = Scan()
        self.status = tk.StringVar(value="Ready. Start with a scan — it only reads your folders.")
        self.filter = tk.StringVar()
        self.protected_mode = tk.BooleanVar(value=False)
        self.destination = tk.StringVar(value=str(profile / "Relocated") if demo else r"G:\AppData")
        if demo:
            (profile / "Relocated").mkdir(exist_ok=True)
        self.action_buttons = []
        self.current_page = "Overview"
        self._style()
        self._layout()
        self.manager = Manager(roots_for(profile), store, self.progress)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self._poll_id = self.after(80, self.poll)
        self.refresh_history()
        self.show_page("Overview")

    def _style(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure(".", font=("Segoe UI", 10), background=BG, foreground=INK)
        style.configure("TFrame", background=BG)
        style.configure("TLabel", background=BG, foreground=INK)
        style.configure("Title.TLabel", font=("Segoe UI Semibold", 24))
        style.configure("Subtitle.TLabel", foreground=MUTED)
        style.configure("Section.TLabel", font=("Segoe UI Semibold", 14))
        style.configure("TButton", padding=(14, 9), background="white", borderwidth=0)
        style.map("TButton", background=[("active", "#e5ebf7"), ("disabled", "#e9edf3")])
        style.configure("Primary.TButton", background=BLUE, foreground="white")
        style.map("Primary.TButton", background=[("active", "#194bc1"), ("disabled", "#93a6ce")])
        style.configure("Treeview", background="white", fieldbackground="white", rowheight=36, borderwidth=0)
        style.configure("Treeview.Heading", background="#e8edf6", font=("Segoe UI Semibold", 10), padding=10)
        style.map("Treeview", background=[("selected", "#dce7ff")], foreground=[("selected", INK)])
        style.configure("TEntry", padding=8)

    def button(self, parent, text, command, *, primary=False, side="left"):
        button = ttk.Button(parent, text=text, command=command,
                            style="Primary.TButton" if primary else "TButton")
        button.pack(side=side, padx=(0, 8))
        self.action_buttons.append(button)
        return button

    def _layout(self):
        sidebar = tk.Frame(self, bg=NAVY, width=205)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)
        tk.Label(sidebar, text="APCleaner", fg="white", bg=NAVY,
                 font=("Segoe UI Semibold", 23)).pack(anchor="w", padx=22, pady=(30, 2))
        tk.Label(sidebar, text="MAKE ROOM FOR MORE", fg="#9db2d5", bg=NAVY,
                 font=("Segoe UI", 8)).pack(anchor="w", padx=24, pady=(0, 32))
        self.nav = {}
        for name, caption in [("Overview", "01   Overview"), ("Clean up", "02   Clean up"),
                              ("App folders", "03   App folders"), ("Recovery", "04   Recovery")]:
            button = tk.Button(sidebar, text=caption, anchor="w", relief="flat", bd=0,
                               bg=NAVY, fg="#c9d6ed", activebackground="#23395d",
                               activeforeground="white", padx=22, pady=14,
                               command=lambda page=name: self.show_page(page))
            button.pack(fill="x", padx=10, pady=3)
            self.nav[name] = button
        tk.Label(sidebar, text=f"LOCAL. PRIVATE.\nIN YOUR CONTROL.\n\nv{__version__} · Windows", justify="left",
                 bg=NAVY, fg="#90a6c9", font=("Segoe UI", 8)).pack(side="bottom", anchor="w", padx=22, pady=26)
        right = ttk.Frame(self)
        right.pack(side="left", fill="both", expand=True, padx=30, pady=24)
        top = ttk.Frame(right)
        top.pack(fill="x", pady=(0, 20))
        self.mode_label = ttk.Label(top, text="ADMINISTRATOR MODE" if windows.is_admin() else "STANDARD MODE", style="Subtitle.TLabel")
        self.mode_label.pack(side="left")
        if self.demo:
            ttk.Label(top, text="DEMO · sample folders only", foreground=BLUE).pack(side="left", padx=16)
        self.button(top, "Administrator mode", self.admin, side="right")
        self.pages = {}
        self.body = ttk.Frame(right)
        self.body.pack(fill="both", expand=True)
        for name in self.nav:
            page = ttk.Frame(self.body)
            self.pages[name] = page
        self._overview(self.pages["Overview"])
        self._cleanup(self.pages["Clean up"])
        self._folders(self.pages["App folders"])
        self._recovery(self.pages["Recovery"])
        footer = ttk.Frame(right)
        footer.pack(fill="x", pady=(18, 0))
        self.progressbar = ttk.Progressbar(footer, mode="indeterminate", length=130)
        self.progressbar.pack(side="right")
        self.cancel_button = ttk.Button(footer, text="Cancel scan", command=self.cancel.set, state="disabled")
        self.cancel_button.pack(side="right", padx=8)
        ttk.Label(footer, textvariable=self.status, wraplength=580, style="Subtitle.TLabel").pack(side="left", fill="x")

    def title_block(self, parent, title, subtitle):
        ttk.Label(parent, text=title, style="Title.TLabel").pack(anchor="w", pady=(2, 8))
        ttk.Label(parent, text=subtitle, style="Subtitle.TLabel", wraplength=870).pack(anchor="w", pady=(0, 24))

    def _overview(self, page):
        self.title_block(page, "A little clarity. A lot more space.",
                         "See what your apps store, clear old caches, and give growing folders a new home.")
        cards = ttk.Frame(page)
        cards.pack(fill="x", pady=(0, 25))
        self.metrics = {}
        for column, (key, label) in enumerate([("total", "APP DATA FOUND"), ("clean", "CLEANUP TO REVIEW"), ("recovery", "IN RECOVERY")]):
            card = tk.Frame(cards, bg="white", padx=20, pady=22)
            card.grid(row=0, column=column, sticky="nsew", padx=(0, 12 if column < 2 else 0))
            cards.columnconfigure(column, weight=1)
            tk.Label(card, text=label, bg="white", fg=MUTED, font=("Segoe UI", 9)).pack(anchor="w")
            value = tk.StringVar(value="—" if key != "recovery" else "0 B")
            self.metrics[key] = value
            tk.Label(card, textvariable=value, bg="white", fg=INK, font=("Segoe UI Semibold", 28)).pack(anchor="w", pady=(10, 0))
        ttk.Label(page, text="Start with a look around", style="Section.TLabel").pack(anchor="w", pady=(0, 8))
        ttk.Label(page, text="A scan measures Local, Roaming and LocalLow app data. It does not change any files.",
                  wraplength=850).pack(anchor="w", pady=(0, 14))
        bar = ttk.Frame(page)
        bar.pack(fill="x")
        self.button(bar, "Scan my app data", self.start_scan, primary=True)
        for number, title, detail in [
            ("1", "Review before you clean", "Only recognized caches and temporary files at least 7 days old are suggested. Nothing is changed automatically."),
            ("2", "Move growing app folders", "Your relocation folder is G:\\AppData. Files are verified, a link preserves the old path, and the original data is removed."),
            ("3", "Stay in control", "Cleanups can be restored from Recovery until you free their space permanently. Registry edits keep their original values.")]:
            row = ttk.Frame(page)
            row.pack(fill="x", pady=(23, 0))
            ttk.Label(row, text=number, foreground=BLUE, font=("Segoe UI Semibold", 17)).pack(side="left", anchor="n", padx=(0, 18))
            content = ttk.Frame(row)
            content.pack(side="left", fill="x", expand=True)
            ttk.Label(content, text=title, font=("Segoe UI Semibold", 11)).pack(anchor="w")
            ttk.Label(content, text=detail, style="Subtitle.TLabel", wraplength=775).pack(anchor="w", pady=(4, 0))

    def table(self, parent, columns):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(frame, columns=[key for key, _, _ in columns], show="headings", selectmode="browse")
        for key, title, width in columns:
            tree.heading(key, text=title)
            tree.column(key, width=width, minwidth=65, stretch=True)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=scroll.set, xscrollcommand=horizontal.set)
        tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        return tree

    def _cleanup(self, page):
        self.title_block(page, "Less clutter. More breathing room.",
                         "Review suggested files first. Close the affected apps before cleaning. Offline caches may need to download again.")
        toolbar = ttk.Frame(page)
        toolbar.pack(fill="x", pady=(0, 16))
        self.button(toolbar, "Review cleanup…", self.review_cleanup, primary=True)
        self.button(toolbar, "Scan again", self.start_scan)
        self.cleanup_note = tk.StringVar(value="Scan your app data to find cleanup candidates.")
        ttk.Label(page, textvariable=self.cleanup_note, style="Subtitle.TLabel").pack(anchor="w", pady=(0, 12))
        self.clean_tree = self.table(page, [("app", "App / location", 180), ("count", "Old files", 90), ("size", "Size", 95), ("reason", "What was found", 360)])
        ttk.Label(page, text="Cleanup moves files to Recovery on the same drive. Use Free space there to permanently delete them and reclaim disk space.",
                  wraplength=850, style="Subtitle.TLabel").pack(anchor="w", pady=(18, 0))

    def _folders(self, page):
        self.title_block(page, "Give your apps room to grow.",
                         "Largest folders appear first. Linked folders are recognized without scanning or changing their destination.")
        toolbar = ttk.Frame(page)
        toolbar.pack(fill="x", pady=(0, 12))
        ttk.Label(toolbar, text="Find an app").pack(side="left", padx=(0, 10))
        ttk.Entry(toolbar, textvariable=self.filter, width=26).pack(side="left")
        self.filter.trace_add("write", lambda *_: self.refresh_folders())
        self.button(toolbar, "Scan again", self.start_scan, side="right")
        ttk.Checkbutton(page, text="Protected relocation · Temp and D3DSCache · requires Administrator mode",
                        variable=self.protected_mode).pack(anchor="w", pady=(0, 10))
        self.folder_tree = self.table(page, [("name", "App folder", 230), ("area", "Location", 100), ("size", "Size", 100), ("state", "Status", 240)])
        self.folder_tree.bind("<<TreeviewSelect>>", self.folder_detail)
        self.folder_info = tk.StringVar(value="Choose an app folder to see its full path.")
        ttk.Label(page, textvariable=self.folder_info, wraplength=870, style="Subtitle.TLabel").pack(anchor="w", pady=12)
        destination_row = ttk.Frame(page)
        destination_row.pack(fill="x", pady=(0, 12))
        ttk.Label(destination_row, text="Move to").pack(side="left", padx=(0, 10))
        ttk.Entry(destination_row, textvariable=self.destination).pack(side="left", fill="x", expand=True, padx=(0, 10))
        self.button(destination_row, "Browse…", self.browse_destination)
        actions = ttk.Frame(page)
        actions.pack(fill="x")
        self.button(actions, "Relocate…", self.relocate, primary=True)
        self.button(actions, "Registry references…", self.existing_registry)
        self.button(actions, "Open folder", self.open_folder)
        self.button(actions, "Remove app data…", self.remove_folder)

    def _recovery(self, page):
        self.title_block(page, "Your changes, with a paper trail.",
                         "Restore a cleanup, undo registry edits, or permanently free cleanup space. Successful relocations keep no original backup.")
        self.history_tree = self.table(page, [("date", "When", 145), ("action", "Action", 115), ("app", "Item", 190), ("size", "To free", 90), ("status", "Status", 180)])
        self.history_tree.configure(selectmode="extended")
        self.history_tree.bind("<Control-a>", lambda _: self.history_tree.selection_set(self.history_tree.get_children()))
        self.history_tree.bind("<<TreeviewSelect>>", self.history_detail)
        self.history_info = tk.StringVar(value="Select a change to inspect its paths and status.")
        ttk.Label(page, textvariable=self.history_info, wraplength=865, style="Subtitle.TLabel").pack(anchor="w", pady=12)
        actions = ttk.Frame(page)
        actions.pack(fill="x")
        self.button(actions, "Restore selected", self.restore)
        self.button(actions, "Undo registry edits", self.undo_registry)
        self.button(actions, "Free selected space…", self.discard)
        self.button(actions, "Open recovery", self.open_backup)
        self.button(actions, "Export history…", self.export_history)
        retry = ttk.Frame(page)
        retry.pack(fill="x", pady=(8, 0))
        self.button(retry, "Retry copy…", self.retry_copy)
        self.button(retry, "Open destination", self.open_destination)
        self.button(retry, "Clear completed history…", self.clear_history)

    def show_page(self, name):
        for page in self.pages.values():
            page.pack_forget()
        self.pages[name].pack(fill="both", expand=True)
        for page, button in self.nav.items():
            button.configure(bg="#28446f" if page == name else NAVY, fg="white" if page == name else "#c9d6ed")
        self.current_page = name

    def progress(self, message):
        # A latest-value mailbox avoids flooding Tk during large scans.
        self.latest_progress = message

    def work(self, job, done, *, cancellable=False):
        if self.busy:
            return
        self.busy = True
        self.cancel.clear()
        self.latest_progress = "Working…"
        self.status.set("Working…")
        for button in self.action_buttons:
            button.configure(state="disabled")
        self.cancel_button.configure(state="normal" if cancellable else "disabled")
        self.progressbar.start(12)
        def run():
            try:
                value = job()
                self.events.put(("done", done, value))
            except Exception as exc:
                self.events.put(("error", None, (exc, traceback.format_exc())))
        threading.Thread(target=run, daemon=True).start()

    def poll(self):
        if self.busy:
            self.status.set(getattr(self, "latest_progress", "Working…")[:140])
        try:
            while True:
                kind, callback, value = self.events.get_nowait()
                self.busy = False
                self.progressbar.stop()
                self.cancel_button.configure(state="disabled")
                for button in self.action_buttons:
                    button.configure(state="normal")
                self.refresh_history()
                if kind == "done":
                    self.status.set("Done.")
                    callback(value)
                else:
                    error, trace = value
                    self.status.set(str(error).splitlines()[0][:140])
                    if not isinstance(error, Cancelled):
                        (self.store.path / "last-error.log").write_text(trace, encoding="utf-8")
                        messagebox.showerror("Operation stopped", str(error), parent=self)
        except queue.Empty:
            pass
        self._poll_id = self.after(80, self.poll)

    def start_scan(self):
        roots = roots_for(self.profile)
        self.work(lambda: scan_roots(roots, self.cancel, self.progress), self.scan_done, cancellable=True)

    def scan_done(self, result):
        self.scan_result = result
        self.metrics["total"].set(format_size(sum(folder.size for folder in result.folders) + result.loose_bytes))
        self.metrics["clean"].set(format_size(sum(file.size for file in result.candidates)))
        self.refresh_folders()
        self.clean_tree.delete(*self.clean_tree.get_children())
        grouped = {}
        for candidate in result.candidates:
            key = f"{candidate.path.relative_to(candidate.root.path).parts[0]} · {candidate.root.name}"
            count, size, reason = grouped.get(key, (0, 0, candidate.reason))
            grouped[key] = count + 1, size + candidate.size, reason
        for name, (count, size, reason) in sorted(grouped.items(), key=lambda pair: pair[1][1], reverse=True):
            self.clean_tree.insert("", "end", values=(name, count, format_size(size), reason))
        self.cleanup_note.set(f"{len(result.candidates):,} files to review · {format_size(sum(file.size for file in result.candidates))}")
        self.status.set(f"Scan complete · {len(result.folders)} folders · {result.skipped} linked, unavailable or protected items skipped. Sizes may be partial.")

    def refresh_folders(self):
        self.folder_tree.delete(*self.folder_tree.get_children())
        search = self.filter.get().casefold()
        for index, folder in enumerate(self.scan_result.folders):
            if search not in folder.path.name.casefold():
                continue
            state = ("Linked · already relocated" if folder.is_link else "Protected · move available" if folder.protected_movable
                     else "Protected" if folder.protected else "App data")
            if folder.skipped and not folder.is_link:
                state += f" · {folder.skipped} skipped"
            self.folder_tree.insert("", "end", iid=str(index), values=(folder.path.name, folder.root.name,
                                   "Not scanned" if folder.is_link else format_size(folder.size), state))

    def selected_folder(self) -> Folder | None:
        selected = self.folder_tree.selection()
        if not selected:
            messagebox.showinfo("Choose an app", "Select an app folder in the list first.", parent=self)
            return None
        return self.scan_result.folders[int(selected[0])]

    def folder_detail(self, _=None):
        selected = self.folder_tree.selection()
        if selected:
            folder = self.scan_result.folders[int(selected[0])]
            path = str(folder.path)
            if folder.is_link:
                try:
                    path += f"\nLinked to: {folder.path.resolve(strict=True)}"
                except OSError:
                    path += "\nLink destination is unavailable."
            self.folder_info.set(path)

    def review_cleanup(self):
        candidates = list(self.scan_result.candidates)
        if not candidates:
            messagebox.showinfo("Nothing to clean yet", "Scan first. Only recognized caches and temporary files older than 7 days are suggested.", parent=self)
            return
        rows = [(str(item.path), format_size(item.size), item.reason) for item in candidates]
        def accepted(indices):
            chosen = [candidates[index] for index in indices]
            if chosen and messagebox.askyesno("Store files in Recovery?", f"Close the affected apps first.\n\nMove {len(chosen):,} files ({format_size(sum(file.size for file in chosen))}) to Recovery?\n\nYou can restore them later. Space is freed only when you remove their recovery copies.", parent=self):
                self.work(lambda: self.manager.clean(chosen), self.cleanup_done)
        SelectionDialog(self, "Review cleanup", "All eligible files are shown below. Click rows to exclude anything you want to keep.", rows,
                        ["File", "Size", "Why it is suggested"], accepted, "Store selected files")

    def cleanup_done(self, report):
        self.scan_result.candidates = []
        self.metrics["clean"].set("Scan again")
        self.clean_tree.delete(*self.clean_tree.get_children())
        self.cleanup_note.set("Cleanup completed. Scan again to refresh suggestions.")
        if report["skipped"]:
            (self.store.path / "cleanup-skipped.txt").write_text("\n".join(report["skipped"]), encoding="utf-8")
        messagebox.showinfo("Cleanup complete", f"Stored {report['count']:,} files ({format_size(report['bytes'])}) in Recovery.\nSkipped {len(report['skipped']):,} changed, locked or unsupported files.\n\nOpen Recovery to restore files or free the space permanently.", parent=self)
        self.show_page("Recovery")

    def browse_destination(self):
        path = filedialog.askdirectory(title="Choose a folder on a fixed NTFS drive", initialdir=self.destination.get(), parent=self)
        if path:
            self.destination.set(path)

    def relocate(self):
        folder = self.selected_folder()
        if not folder:
            return
        if folder.is_link or (folder.protected and not folder.protected_movable):
            messagebox.showinfo("This folder cannot be moved", "Critical Windows-managed and already-linked folders cannot be moved here. Protected relocation supports Local/Temp and Local/D3DSCache.", parent=self)
            return
        if folder.protected and not self.protected_mode.get():
            messagebox.showinfo("Enable protected relocation", "Enable Administrator mode and tick Protected relocation above the folder list. Whole-folder removal remains disabled for protected folders.", parent=self)
            return
        self.begin_relocation(folder.path, Path(self.destination.get()), protected_mode=folder.protected)

    def begin_relocation(self, source, base, *, protected_mode=False):
        def ready(plan):
            RelocationDialog(self, plan, lambda mode: self.registry_flow(
                source, Path(plan["target"]), relocation=True, mode=mode,
                protected_mode=protected_mode, preview=plan))
        self.work(lambda: self.manager.relocation_preview(source, base, protected_mode=protected_mode), ready)

    def retry_copy(self):
        record = self.selected_record()
        if not record:
            return
        if record["kind"] != "relocation" or record["status"] != "copy failed":
            messagebox.showinfo("Choose a failed copy", "Select a relocation marked copy failed. For a completed move with leftover originals, use Free selected space.", parent=self)
            return
        self.begin_relocation(Path(record["source"]), Path(record["target"]).parent.parent,
                              protected_mode=record.get("protected_mode", False))

    def registry_flow(self, source, target, *, relocation, mode="new", protected_mode=False, preview=None):
        def preview_done(result):
            matches, skipped = result
            def accepted(indices):
                changes = [matches[index] for index in indices]
                description = (f"Move {source.name}\n\nFrom: {source}\nTo: {target}\n\nThe copy is verified before the original data is permanently removed. No original backup is kept. A folder link preserves the old path.\n\n" if relocation else f"Update registry references for the existing link:\n{source}\n→ {target}\n\n")
                if relocation:
                    description += f"Destination choice: {dict(new='New folder', merge='Merge / resume', overwrite='Replace conflicting files', restart='Clear and restart')[mode]}. Copied files use destination access permissions.\n"
                    if preview is not None:
                        _, removed = Manager.destination_changes(preview, mode)
                        description += f"{len(removed)} existing destination items will be permanently deleted without backup before copying.\n\n"
                description += f"Update {len(changes)} selected registry references. Original registry values are saved for undo.\n\nClose this app and its background processes before continuing. Proceed?"
                if not messagebox.askyesno("Confirm relocation" if relocation else "Confirm registry updates", description, parent=self):
                    return
                def execute():
                    if relocation:
                        record = self.manager.relocate(source, target.parent.parent, mode=mode,
                                                       protected_mode=protected_mode, preview=preview)
                    else:
                        plain_path(source.parent)
                        if not source.is_junction() or source.resolve() != target.resolve():
                            raise SafetyError("The existing folder link has changed. Scan again.")
                        import uuid
                        import time
                        record = {"id": uuid.uuid4().hex, "kind": "registry update", "source": str(source),
                                  "target": str(target), "status": "registry updated", "size": 0,
                                  "created": time.strftime("%Y-%m-%d %H:%M:%S")}
                        self.store.add(record)
                    report = registry.apply(record, changes, self.store) if changes else {"changed": 0, "skipped": []}
                    return record, report
                self.work(execute, self.relocation_done)
            if matches:
                rows = [(f"{item['hive']}\\{item['key']} [{item['view']}-bit] · {item['name'] or '(Default)'}",
                         str(item["old"]), str(item["new"])) for item in matches]
                SelectionDialog(self, "Review registry references", f"Select the path references to update. {skipped} registry keys were inaccessible. Embedded/indirect references and Classes keys are not changed.",
                                rows, ["Registry value", "Current value", "New value"], accepted,
                                "Continue to relocation" if relocation else "Update selected values")
            elif relocation:
                accepted([])
            else:
                messagebox.showinfo("No matching references", f"No supported path references were found in Software keys. {skipped} keys were inaccessible. Existing folder links still work without registry edits.", parent=self)
        include_machine = windows.is_admin()
        self.work(lambda: ([], 0) if self.demo else registry.preview(source, target, machine=include_machine, profile=self.profile,
                                          cancel=self.cancel, progress=self.progress), preview_done, cancellable=True)

    def existing_registry(self):
        folder = self.selected_folder()
        if not folder:
            return
        if not folder.is_link or (folder.protected and not folder.protected_movable):
            messagebox.showinfo("Choose a relocated folder", "Select an existing linked app folder. New relocations include their own registry preview.", parent=self)
            return
        try:
            target = plain_path(folder.path.resolve(strict=True))
            if not target.is_dir():
                raise SafetyError("The link destination is not a folder.")
            self.registry_flow(folder.path, target, relocation=False)
        except (OSError, SafetyError) as exc:
            messagebox.showerror("Cannot inspect this link", str(exc), parent=self)

    def relocation_done(self, result):
        record, report = result
        self.refresh_history()
        self.show_page("Recovery")
        messagebox.showinfo("Changes complete", f"{record['source']}\n→ {record['target']}\n\n{report['changed']} registry values updated. {len(report['skipped'])} skipped.\nOriginal registry values are saved in Recovery.\n\nSuccessful relocations retain no original data backup. Scan again to refresh the folder list.", parent=self)

    def remove_folder(self):
        folder = self.selected_folder()
        if not folder:
            return
        if folder.protected or folder.is_link:
            messagebox.showinfo("Protected folder", "Windows-managed and linked folders cannot be removed here.", parent=self)
            return
        dialog = tk.Toplevel(self)
        dialog.title("Remove app data")
        dialog.geometry("620x340")
        dialog.configure(bg=BG)
        dialog.transient(self)
        dialog.grab_set()
        ttk.Label(dialog, text=f"Remove {folder.path.name} data?", style="Section.TLabel").pack(anchor="w", padx=24, pady=(24, 12))
        ttk.Label(dialog, text="This may remove settings, sign-ins, saved projects and offline files. Folder size does not tell us whether an app is uninstalled. Uninstall the app first, or confirm you intend to reset it. Close all its processes.\n\nThe folder will go to Recovery until you permanently free its space.", wraplength=570).pack(anchor="w", padx=24)
        ttk.Label(dialog, text=f"Type {folder.path.name} to confirm:").pack(anchor="w", padx=24, pady=(16, 6))
        value = tk.StringVar()
        ttk.Entry(dialog, textvariable=value).pack(fill="x", padx=24)
        def accept():
            if value.get() != folder.path.name:
                return
            dialog.destroy()
            self.work(lambda: self.manager.quarantine(folder.path), lambda _: self.action_done("The folder is in Recovery. Scan again to refresh your folder list."))
        ttk.Button(dialog, text="Move to Recovery", command=accept).pack(anchor="e", padx=24, pady=16)

    def refresh_history(self):
        if not hasattr(self, "history_tree"):
            return
        self.history_tree.delete(*self.history_tree.get_children())
        total = 0
        for index in reversed(range(len(self.store.records))):
            record = self.store.records[index]
            size = recovery_size(record)
            status = "Relocated · cleanup pending" if record["status"] == "deleting" and record["kind"] == "relocation" else record["status"]
            if status == "relocated":
                status = "Relocated · original removed"
            needs_review = record["status"] in {"preparing", "switching", "restoring", "needs attention", "copy failed"}
            self.history_tree.insert("", "end", iid=str(index), values=(record["created"], record["kind"], Path(record["source"]).name,
                                     "Review" if needs_review else format_size(size), status))
            total += size
        self.metrics["recovery"].set(format_size(total))

    def selected_record(self):
        selected = self.history_tree.selection()
        if not selected:
            messagebox.showinfo("Choose a change", "Select an item in Recovery first.", parent=self)
            return None
        return self.store.records[int(selected[0])]

    def history_detail(self, _=None):
        selected = self.history_tree.selection()
        if selected:
            record = self.store.records[int(selected[0])]
            detail = f"Original: {record['source']}"
            if record.get("target"):
                detail += f"\nDestination: {record['target']}"
            elif record.get("backup"):
                detail += f"\nRecovery: {record['backup']}"
            detail += f"\nOriginal operation size: {format_size(record.get('size', 0))}"
            status = record["status"]
            if status == "relocated":
                detail += "\nOriginal data already removed. Nothing remains to free; this row is history."
            elif status == "retried":
                detail += "\nReplaced by a later relocation attempt. Use its newer history entry."
            elif status in {"backup removed", "restored", "not moved", "registry updated"}:
                detail += "\nNo recovery copy remains to free for this entry."
            elif status == "copy failed":
                detail += "\nCopy incomplete. Use Retry copy to review the destination and resume or clear it."
            elif can_discard(record):
                detail += f"\nRemaining recovery data: {format_size(recovery_size(record))}"
            if record.get("error") and status != "retried":
                detail += f"\nAttention: {record['error']}"
            self.history_info.set(detail)

    def restore(self):
        records = self.selected_records()
        if records and messagebox.askyesno("Restore selected items?", f"Close the affected apps first. Existing files are never overwritten.\n\nRestore {len(records)} selected items from Recovery?", parent=self):
            self.work(lambda: self.batch(records, self.manager.restore), self.batch_done)

    def undo_registry(self):
        record = self.selected_record()
        if not record:
            return
        if not record.get("registry"):
            messagebox.showinfo("No registry edits", "This operation has no saved registry edits.", parent=self)
            return
        if messagebox.askyesno("Undo registry edits?", "Restore the saved registry values? Values changed by another app will be left untouched. This does not move any files.", parent=self):
            self.work(lambda: registry.apply(record, [], self.store, undo=True),
                      lambda report: self.action_done(f"Restored {report['changed']} registry values. Skipped {len(report['skipped'])} changed or unavailable values."))

    def discard(self):
        selected = self.selected_records()
        if not selected:
            return
        records = [record for record in selected if can_discard(record)]
        if not records:
            messagebox.showinfo("Nothing to free", "The selected entries have no recovery copies ready for removal. Successful relocations already removed their original data; their rows remain as history.\n\nFor a failed copy, use Retry copy. For an entry marked needs attention, review its details.", parent=self)
            return
        skipped = len(selected) - len(records)
        note = f"\n\n{skipped} other selected history entries will be left unchanged." if skipped else ""
        if messagebox.askyesno("Permanently free space?", f"Permanently delete {len(records)} selected recovery copies?\n\nUp to {format_size(sum(recovery_size(item) for item in records))} can be released. This cannot be undone and does not use the Recycle Bin.\n\nFor completed moves with pending cleanup, only leftover original data is deleted; the linked destination stays in use.{note}", icon="warning", parent=self):
            self.work(lambda: self.batch(records, self.manager.discard), self.batch_done)

    def selected_records(self):
        selected = self.history_tree.selection()
        if not selected:
            messagebox.showinfo("Select recovery items", "Select one or more rows. Hold Ctrl or Shift to select several, or press Ctrl+A to select all.", parent=self)
        return [self.store.records[int(index)] for index in selected]

    def clear_history(self):
        def reviewed(records):
            if not records:
                messagebox.showinfo("No completed history to clear", "Pending, failed, and uncertain operations stay in Recovery until they are resolved.", parent=self)
                return
            undo = sum(bool(record.get("registry")) for record in records)
            note = (f"\n\n{undo} entries contain saved registry edits. Clearing them also removes their registry undo information. "
                    "Use Export history first if you want to keep those records." if undo else "")
            if messagebox.askyesno("Clear completed history?", f"Remove {len(records)} completed entries from the Recovery list?\n\nThis clears history only. No app files or registry values will be changed. Pending and failed operations will remain.{note}\n\nCleared history cannot be restored here.", icon="warning", parent=self):
                self.work(lambda: self.manager.clear_history(records),
                          lambda count: self.action_done(f"Cleared {count} completed history entries. No app files were deleted."))
        self.work(self.manager.clearable_history, reviewed)

    def batch(self, records, action):
        completed, errors = 0, []
        for record in records:
            try:
                action(record)
                completed += 1
            except (OSError, SafetyError) as exc:
                errors.append(f"{record['source']}: {exc}")
        return completed, errors

    def batch_done(self, result):
        completed, errors = result
        if errors:
            (self.store.path / "recovery-skipped.txt").write_text("\n".join(errors), encoding="utf-8")
            self.refresh_history()
            messagebox.showwarning("Some items need attention", f"Completed {completed} items. {len(errors)} items need attention.\n\n" +
                                   "\n\n".join(errors[:3]) + "\n\nFull details are in recovery-skipped.txt in the APCleaner history folder.", parent=self)
        else:
            self.action_done(f"Completed {completed} items. Scan again to refresh folder sizes.")

    def action_done(self, message):
        self.refresh_history()
        self.history_info.set("Select a change to inspect its paths and status.")
        messagebox.showinfo("Done", message, parent=self)

    def open_path(self, path):
        try:
            if not path.exists():
                raise OSError("This path is no longer available.")
            os.startfile(path)
        except OSError as exc:
            messagebox.showerror("Cannot open folder", str(exc), parent=self)

    def open_folder(self):
        folder = self.selected_folder()
        if folder:
            self.open_path(folder.path)

    def open_backup(self):
        record = self.selected_record()
        if record:
            self.open_path(Path(record.get("backup", str(self.store.path))).parent)

    def open_destination(self):
        record = self.selected_record()
        if record and record.get("target"):
            self.open_path(Path(record["target"]))

    def export_history(self):
        path = filedialog.asksaveasfilename(title="Export recovery history", defaultextension=".json", initialfile="APCleaner-history.json", filetypes=[("JSON", "*.json")], parent=self)
        if path:
            try:
                Path(path).write_text(json.dumps({"version": 1, "operations": self.store.records}, indent=2), encoding="utf-8")
            except OSError as exc:
                messagebox.showerror("Export failed", str(exc), parent=self)

    def admin(self):
        if windows.is_admin():
            messagebox.showinfo("Administrator mode", "You are already running as administrator. Machine-wide registry references are included in previews. File operations manage only AppData. Protected relocation supports Temp and D3DSCache.", parent=self)
            return
        if self.demo:
            messagebox.showinfo("Demo mode", "Start the normal app to use administrator mode.", parent=self)
            return
        self.lock.close()
        try:
            windows.elevate(self.profile)
        except OSError as exc:
            self.lock = windows.InstanceLock(self.store.path / "instance.lock")
            messagebox.showinfo("Administrator mode", str(exc), parent=self)
            return
        self.destroy()

    def close(self):
        if self.busy:
            messagebox.showinfo("Please wait", "A task is still running. You can cancel a scan; file operations must finish before closing.", parent=self)
            return
        self.lock.close()
        self.destroy()

    def destroy(self):
        if getattr(self, "_poll_id", None) is not None:
            self.after_cancel(self._poll_id)
            self._poll_id = None
        super().destroy()
