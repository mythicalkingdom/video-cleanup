#!/usr/bin/env python3
"""Small Tk front end for strip_ads.py: build a batch of video files / folders, then
remove their advertisement chapters in a background thread."""
import json
import queue
import threading
import tkinter as tk
from dataclasses import replace
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

import strip_ads

SETTINGS_FILE = Path.home() / ".strip_ads_gui.json"
DEFAULTS = {"input_dir": "", "output_dir": "", "skip_start": "5", "skip_end": "5"}
FILETYPES = [("Video files", "*.mp4 *.m4v *.mov *.mkv"), ("All files", "*.*")]
PENDING = ("Queued", "Cancelled")           # statuses (or prefixes) that Start will run


def load_settings():
    try:
        data = json.loads(SETTINGS_FILE.read_text())
        return {**DEFAULTS, **{k: str(v) for k, v in data.items() if k in DEFAULTS}}
    except (OSError, ValueError):
        return dict(DEFAULTS)


class App:
    def __init__(self, root):
        self.root = root
        root.title("Strip ads")
        root.minsize(760, 560)
        self.settings = load_settings()
        self.items = {}                      # tree iid -> {"src", "rel", "opts"}
        self.q = queue.Queue()
        self.running = False
        self.stop_event = threading.Event()
        self.quit_when_done = False
        self.counts = {"done": 0, "skipped": 0, "failed": 0}
        self.batch_size = 0

        self.v_keyframe = tk.BooleanVar(value=False)
        self.v_start_on = tk.BooleanVar(value=False)
        self.v_end_on = tk.BooleanVar(value=False)
        self.v_start = tk.StringVar(value=self.settings["skip_start"])
        self.v_end = tk.StringVar(value=self.settings["skip_end"])
        self.v_subs = tk.BooleanVar(value=False)
        self.v_recursive = tk.BooleanVar(value=False)
        self.v_output = tk.StringVar(value=self.settings["output_dir"])
        self.v_summary = tk.StringVar(value="Add files or folders to build a batch.")

        self.build_ui()
        self.check_tools()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self.poll)

    # ------------------------------------------------------------ UI

    def build_ui(self):
        pad = {"padx": 8, "pady": 4}
        root = self.root

        opt = ttk.LabelFrame(root, text="Options for the items you add next")
        opt.pack(fill="x", **pad)
        self.cb_keyframe = ttk.Checkbutton(
            opt, text="Keyframe cuts only (no re-encoding; a little ad may remain)",
            variable=self.v_keyframe)
        self.cb_keyframe.grid(row=0, column=0, columnspan=4, sticky="w", padx=6, pady=2)
        self.start_entry = self.seconds_row(opt, 1, "Skip start", self.v_start_on, self.v_start)
        self.end_entry = self.seconds_row(opt, 2, "Skip end", self.v_end_on, self.v_end)
        ttk.Checkbutton(opt, text="Include subtitles", variable=self.v_subs).grid(
            row=3, column=0, columnspan=2, sticky="w", padx=6, pady=2)
        ttk.Checkbutton(opt, text="Include subfolders (for folders)",
                        variable=self.v_recursive).grid(
            row=3, column=2, columnspan=2, sticky="w", padx=6, pady=2)
        self.btn_files = ttk.Button(opt, text="Add files…", command=self.add_files)
        self.btn_files.grid(row=0, column=5, padx=6, pady=2, sticky="e")
        self.btn_folder = ttk.Button(opt, text="Add folder…", command=self.add_folder)
        self.btn_folder.grid(row=1, column=5, padx=6, pady=2, sticky="e")
        opt.columnconfigure(4, weight=1)

        lst = ttk.Frame(root)
        lst.pack(fill="both", expand=True, **pad)
        self.tree = ttk.Treeview(lst, columns=("file", "options", "status"),
                                 show="headings", selectmode="extended", height=8)
        for col, text, width in (("file", "File", 340), ("options", "Options", 200),
                                 ("status", "Status", 200)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor="w", stretch=col != "options")
        self.tree.tag_configure("done", foreground="#1a7f37")
        self.tree.tag_configure("failed", foreground="#cf222e")
        self.tree.tag_configure("skipped", foreground="#6e7781")
        sb = ttk.Scrollbar(lst, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        row = ttk.Frame(root)
        row.pack(fill="x", **pad)
        self.btn_remove = ttk.Button(row, text="Remove selected", command=self.remove_selected)
        self.btn_remove.pack(side="left")
        self.btn_clear = ttk.Button(row, text="Clear list", command=self.clear_all)
        self.btn_clear.pack(side="left", padx=6)

        out = ttk.Frame(root)
        out.pack(fill="x", **pad)
        ttk.Label(out, text="Output folder:").pack(side="left")
        ttk.Entry(out, textvariable=self.v_output).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(out, text="Browse…", command=self.browse_output).pack(side="left")
        ttk.Button(out, text="Beside originals", command=lambda: self.v_output.set("")
                   ).pack(side="left", padx=(6, 0))
        ttk.Label(root, text="Leave empty to save each result next to its original. "
                  "Existing files are never overwritten (a number is added).",
                  foreground="#6e7781").pack(anchor="w", padx=10)

        run = ttk.Frame(root)
        run.pack(fill="x", **pad)
        self.btn_start = ttk.Button(run, text="Start", command=self.start)
        self.btn_start.pack(side="left")
        self.btn_stop = ttk.Button(run, text="Stop after current file", command=self.stop,
                                   state="disabled")
        self.btn_stop.pack(side="left", padx=6)
        ttk.Label(run, textvariable=self.v_summary).pack(side="left", padx=10)
        self.progress = ttk.Progressbar(root, mode="determinate")
        self.progress.pack(fill="x", padx=8)

        self.log = ScrolledText(root, height=8, state="disabled", wrap="word")
        self.log.pack(fill="both", expand=True, **pad)

        for var in (self.v_start_on, self.v_end_on):
            var.trace_add("write", lambda *_: self.sync_entries())
        self.sync_entries()

    def seconds_row(self, parent, row, label, on_var, text_var):
        ttk.Checkbutton(parent, text=label, variable=on_var).grid(
            row=row, column=0, sticky="w", padx=6, pady=2)
        entry = ttk.Entry(parent, textvariable=text_var, width=6)
        entry.grid(row=row, column=1, sticky="w", pady=2)
        ttk.Label(parent, text="seconds (cut at nearest keyframe)").grid(
            row=row, column=2, columnspan=2, sticky="w", padx=4)
        return entry

    def sync_entries(self):
        self.start_entry.configure(state="normal" if self.v_start_on.get() else "disabled")
        self.end_entry.configure(state="normal" if self.v_end_on.get() else "disabled")

    def check_tools(self):
        try:
            strip_ads.check_dependencies(exact=False)
        except strip_ads.DependencyError as e:
            messagebox.showerror("FFmpeg not found", str(e))
            self.root.after(0, self.root.destroy)
            raise SystemExit(1)
        try:
            strip_ads.check_dependencies(exact=True)
        except strip_ads.DependencyError as e:
            messagebox.showwarning("Exact cuts unavailable", str(e))
            self.v_keyframe.set(True)
            self.cb_keyframe.configure(state="disabled")

    # ------------------------------------------------------------ settings / log

    def save_settings(self):
        self.settings["output_dir"] = self.v_output.get().strip()
        self.settings["skip_start"] = self.v_start.get().strip() or DEFAULTS["skip_start"]
        self.settings["skip_end"] = self.v_end.get().strip() or DEFAULTS["skip_end"]
        try:
            SETTINGS_FILE.write_text(json.dumps(self.settings, indent=2))
        except OSError:
            pass

    def log_line(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    # ------------------------------------------------------------ building the batch

    def current_options(self):
        """Options snapshot from the panel, or None (after telling the user) if invalid."""
        secs = []
        for on, var, name in ((self.v_start_on, self.v_start, "start"),
                              (self.v_end_on, self.v_end, "end")):
            if not on.get():
                secs.append(0.0)
                continue
            try:
                value = float(var.get())
                if value <= 0:
                    raise ValueError
            except ValueError:
                messagebox.showerror("Invalid seconds",
                                     f"Enter a number of seconds greater than 0 for skip {name}.")
                return None
            secs.append(value)
        return strip_ads.Options(exact=not self.v_keyframe.get(), skip_start=secs[0],
                                 skip_end=secs[1], subtitles=self.v_subs.get())

    @staticmethod
    def describe(opts, recursive):
        parts = ["keyframe cuts" if not opts.exact else "exact cuts"]
        if opts.skip_start:
            parts.append(f"skip start {opts.skip_start:g}s")
        if opts.skip_end:
            parts.append(f"skip end {opts.skip_end:g}s")
        if opts.subtitles:
            parts.append("subtitles")
        if recursive:
            parts.append("subfolders")
        return ", ".join(parts)

    def add_paths(self, paths):
        opts = self.current_options()
        if opts is None:
            return
        recursive = self.v_recursive.get()
        found = strip_ads.gather_inputs(paths, recursive)
        if not found:
            messagebox.showinfo("Nothing to add", "No video files were found there.")
            return
        queued = {it["src"] for iid, it in self.items.items()
                  if self.tree.set(iid, "status") in PENDING}
        added = 0
        for src, rel in found:
            if src in queued:
                continue
            iid = self.tree.insert("", "end", values=(
                str(src), self.describe(opts, recursive and rel != Path(".")), "Queued"))
            self.items[iid] = {"src": src, "rel": rel, "opts": replace(opts)}
            added += 1
        self.log_line(f"Added {added} file(s)" + (f" ({len(found) - added} already queued)"
                                                  if added < len(found) else ""))
        self.update_summary()

    def initial_dir(self):
        d = self.settings["input_dir"]
        return d if d and Path(d).is_dir() else None

    def add_files(self):
        names = filedialog.askopenfilenames(title="Add video files", filetypes=FILETYPES,
                                            initialdir=self.initial_dir())
        if names:
            self.settings["input_dir"] = str(Path(names[0]).parent)
            self.save_settings()
            self.add_paths(names)

    def add_folder(self):
        name = filedialog.askdirectory(title="Add a folder of videos", mustexist=True,
                                       initialdir=self.initial_dir())
        if name:
            self.settings["input_dir"] = str(Path(name).parent)
            self.save_settings()
            self.add_paths([name])

    def browse_output(self):
        start = self.v_output.get().strip()
        name = filedialog.askdirectory(title="Choose the output folder",
                                       initialdir=start if start and Path(start).is_dir() else None)
        if name:
            self.v_output.set(name)
            self.save_settings()

    def remove_selected(self):
        for iid in self.tree.selection():
            self.tree.delete(iid)
            self.items.pop(iid, None)
        self.update_summary()

    def clear_all(self):
        for iid in list(self.items):
            self.tree.delete(iid)
        self.items.clear()
        self.update_summary()

    def update_summary(self):
        pending = sum(1 for iid in self.items if self.is_pending(iid))
        self.v_summary.set(f"{pending} file(s) waiting" if self.items
                           else "Add files or folders to build a batch.")

    def is_pending(self, iid):
        status = self.tree.set(iid, "status")
        return status in PENDING or status.startswith("Failed")

    # ------------------------------------------------------------ running

    def set_running(self, running):
        self.running = running
        idle = "disabled" if running else "normal"
        for b in (self.btn_files, self.btn_folder, self.btn_remove, self.btn_clear, self.btn_start):
            b.configure(state=idle)
        self.btn_stop.configure(state="normal" if running else "disabled")

    def start(self):
        todo = [iid for iid in self.items if self.is_pending(iid)]
        if not todo:
            messagebox.showinfo("Nothing to do", "There are no waiting files in the list.")
            return
        out = self.v_output.get().strip()
        outroot = Path(out).expanduser() if out else None
        if outroot:
            try:
                outroot.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                messagebox.showerror("Output folder", f"Can't use that output folder:\n{e}")
                return
        self.save_settings()
        for iid in todo:
            self.tree.item(iid, tags=())
            self.tree.set(iid, "status", "Queued")
        self.counts = {"done": 0, "skipped": 0, "failed": 0}
        self.batch_size = len(todo)
        self.progress.configure(maximum=len(todo), value=0)
        self.stop_event.clear()
        self.set_running(True)
        batch = [(iid, self.items[iid]) for iid in todo]
        threading.Thread(target=self.worker, args=(batch, outroot), daemon=True).start()
        self.v_summary.set(f"Working… 0 of {len(todo)}")

    def stop(self):
        self.stop_event.set()
        self.btn_stop.configure(state="disabled")
        self.v_summary.set("Stopping after the current file…")

    def worker(self, batch, outroot):
        """Runs in a background thread; talks to the UI only through the queue."""
        for iid, item in batch:
            if self.stop_event.is_set():
                self.q.put(("status", iid, "Cancelled", None))
                continue
            self.q.put(("status", iid, "Running…", None))
            outdir = outroot / item["rel"] if outroot else item["src"].parent
            try:
                kind, detail = strip_ads.process(item["src"], outdir, item["opts"],
                                                 log=lambda m: self.q.put(("log", m)))
                if kind == "done":
                    self.q.put(("status", iid, f"Done → {detail.name}", "done"))
                else:
                    self.q.put(("status", iid, f"Skipped: {detail}", "skipped"))
            except Exception as e:                       # report, keep going with the batch
                self.q.put(("log", f"{item['src'].name}: failed: {e}"))
                self.q.put(("status", iid, f"Failed: {str(e).splitlines()[0][:120]}", "failed"))
        self.q.put(("finished",))

    def poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                if msg[0] == "log":
                    self.log_line(msg[1])
                elif msg[0] == "status":
                    _, iid, text, kind = msg
                    if self.tree.exists(iid):
                        self.tree.set(iid, "status", text)
                        self.tree.item(iid, tags=(kind,) if kind else ())
                    if kind:
                        self.counts[kind] += 1
                        done = sum(self.counts.values())
                        self.progress.configure(value=done)
                        self.v_summary.set(f"Working… {done} of {self.batch_size}")
                elif msg[0] == "finished":
                    self.finish()
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def finish(self):
        self.set_running(False)
        c = self.counts
        stopped = " (stopped early)" if self.stop_event.is_set() else ""
        self.v_summary.set(f"Finished{stopped}: {c['done']} done, {c['skipped']} skipped, "
                           f"{c['failed']} failed")
        self.log_line(self.v_summary.get())
        if self.quit_when_done:
            self.root.destroy()

    def on_close(self):
        self.save_settings()
        if self.running:
            if not messagebox.askyesno("Batch running",
                                       "A batch is running. Stop after the current file and quit?"):
                return
            self.quit_when_done = True
            self.stop()
            return
        self.root.destroy()


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
