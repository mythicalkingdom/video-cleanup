#!/usr/bin/env python3
"""Small Tk front end for video_cleanup.py: build a batch of video files / folders, then
remove their advertisement chapters in a background thread.

The look (white panels, dark-red flat buttons, navy headings, thin auto-hiding
scrollbars, clam theme) follows the mk_ssh project.
"""
import json
import os
import platform
import queue
import sys
import threading
import tkinter as tk
from dataclasses import replace
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont

import video_cleanup

def default_settings_path():
    """%APPDATA%\\Video Cleanup\\settings.json on Windows, ~/.video_cleanup_gui.json elsewhere."""
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home()) / "Video Cleanup" / "settings.json"
    return Path.home() / ".video_cleanup_gui.json"


SETTINGS_FILE = default_settings_path()
LEGACY_SETTINGS_FILE = Path.home() / ".strip_ads_gui.json"     # from before the rename
SIDES = ("left", "right", "top", "bottom")
DEFAULTS = {"input_dir": "", "output_dir": "", "skip_start": "5", "skip_end": "5", "quality": "18",
            **{f"crop_{side}": "0" for side in SIDES}}
FILETYPES = [("Video files", "*.mp4 *.m4v *.mov *.mkv"), ("All files", "*.*")]
PENDING = ("Queued", "Cancelled")           # statuses (or prefixes) that Start will run

# --- palette (same colours as mk_ssh) -------------------------------------------
PRIMARY = "#9b3d3d"        # soft brick red: primary buttons, progress
PRIMARY_HOVER = "#b04f4f"
NAVY = "#3d5a8a"           # headings
BORDER = "#d0d0d0"
TEXT = "#333333"
MUTED = "#666666"
SELECT = "#0078d4"         # selected row
HOVER_BG = "#f0f4ff"
SURFACE = "#f3f4f7"        # table header / disabled fields
GREEN = "#1a7f37"
RED = "#cf222e"
AMBER = "#9a6700"


def get_resource_path(relative_path):
    """File next to this script, or inside a PyInstaller bundle."""
    if hasattr(sys, "_MEIPASS"):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), relative_path)


def pick_family(root, *candidates, fallback):
    """First installed font family from candidates (Segoe UI/Consolas aren't on Linux)."""
    installed = set(tkfont.families(root))
    return next((c for c in candidates if c in installed), fallback)


def load_settings():
    path = SETTINGS_FILE if SETTINGS_FILE.exists() else LEGACY_SETTINGS_FILE
    try:
        data = json.loads(path.read_text())
        return {**DEFAULTS, **{k: str(v) for k, v in data.items() if k in DEFAULTS}}
    except (OSError, ValueError):
        return dict(DEFAULTS)


class ThinScrollbar(tk.Canvas):
    """Minimal overlay scrollbar (from mk_ssh): a thin pill-shaped thumb drawn on a small
    canvas, overlaid on the scrolled widget's edge. Auto-hides when the content fits
    (place/place_forget, so there is no layout shift), supports click-to-jump, thumb
    dragging and hover highlight. Speaks the standard scrollbar protocol: point the
    widget's yscrollcommand at .set() and use the widget's yview as command."""

    THUMB = "#c8ccd4"
    THUMB_ACTIVE = "#9aa0a8"
    THICKNESS = 10
    MIN_THUMB = 24          # px: keep the thumb grabbable

    def __init__(self, master, orient="vertical", command=None, bg="white"):
        self.orient = orient
        self.command = command
        self._first, self._last = 0.0, 1.0
        self._visible = False
        self._drag_y = self._drag_x = 0
        self._drag_first = 0.0
        w, h = (self.THICKNESS, 100) if orient == "vertical" else (100, self.THICKNESS)
        super().__init__(master, width=w, height=h, bg=bg,
                         highlightthickness=0, bd=0, cursor="arrow")
        self.bind("<Button-1>", self._on_click)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", lambda e: self._paint(active=False))
        self.bind("<Enter>", lambda e: self._paint(active=True))
        self.bind("<Leave>", lambda e: self._paint(active=False))
        self.bind("<Configure>", lambda e: self._paint())

    def set(self, first, last):
        self._first, self._last = float(first), float(last)
        self._relayout()

    def _needed(self):
        return self._last - self._first < 1.0

    def _relayout(self):
        if self._needed():
            if not self._visible:
                if self.orient == "vertical":
                    self.place(relx=1.0, rely=0.0, relheight=1.0, anchor="ne",
                               width=self.THICKNESS)
                else:
                    self.place(relx=0.0, rely=1.0, relwidth=1.0, anchor="sw",
                               height=self.THICKNESS)
                self._visible = True
                self.update_idletasks()
            self._paint()
        elif self._visible:
            self.place_forget()
            self._visible = False

    def _metrics(self):
        """Return (track_length, thumb_length, scrollable_track, thumb_start)."""
        length = self.winfo_height() if self.orient == "vertical" else self.winfo_width()
        span = self._last - self._first
        thumb_len = max(span * length, self.MIN_THUMB)
        track = max(length - thumb_len, 1)
        return length, thumb_len, track, self._first * track

    def _paint(self, active=False):
        self.delete("all")
        if not self._needed():
            return
        color = self.THUMB_ACTIVE if active else self.THUMB
        _, thumb_len, _, start = self._metrics()
        if self.orient == "vertical":
            t = self.winfo_width()
            x0, x1, y0, y1 = 2, t - 2, start, start + thumb_len
        else:
            t = self.winfo_height()
            y0, y1, x0, x1 = 2, t - 2, start, start + thumb_len
        r = (x1 - x0) / 2.0
        if thumb_len >= 2 * r and r > 0:       # pill: rounded caps + body
            self.create_rectangle(x0, y0 + r, x1, y1 - r, fill=color, outline=color)
            self.create_oval(x0, y0, x1, y0 + 2 * r, fill=color, outline=color)
            self.create_oval(x0, y1 - 2 * r, x1, y1, fill=color, outline=color)
        else:
            self.create_rectangle(x0, y0, x1, y1, fill=color, outline=color)

    def _on_click(self, e):
        _, thumb_len, track, start = self._metrics()
        if self.orient == "vertical":
            pos, other, thick = e.y, e.x, self.winfo_width()
        else:
            pos, other, thick = e.x, e.y, self.winfo_height()
        in_band = 0 <= other <= thick
        if in_band and start <= pos <= start + thumb_len:      # start dragging
            if self.orient == "vertical":
                self._drag_y = e.y
            else:
                self._drag_x = e.x
            self._drag_first = self._first
            self._paint(active=True)
        elif in_band:                                          # jump: centre thumb on click
            frac = (pos - thumb_len / 2) / track
            self.command("moveto", max(0.0, min(frac, 1.0 - (self._last - self._first))))

    def _on_drag(self, e):
        _, _, track, _ = self._metrics()
        delta = e.y - self._drag_y if self.orient == "vertical" else e.x - self._drag_x
        frac = self._drag_first + delta / track
        self.command("moveto", max(0.0, min(frac, 1.0 - (self._last - self._first))))
        self._paint(active=True)


class App:
    def __init__(self, root):
        self.root = root
        root.title("Video Cleanup")
        # fit small laptop screens (e.g. 1366x768) as well as big ones
        height = min(950, max(560, root.winfo_screenheight() - 90))
        root.geometry(f"920x{height}")
        root.minsize(780, min(720, height))
        root.configure(bg="white")
        icon = get_resource_path("video_cleanup.png")       # optional: drop a PNG here
        if os.path.exists(icon):
            try:
                self._icon = tk.PhotoImage(file=icon)
                root.iconphoto(True, self._icon)
            except tk.TclError:
                pass

        self.ui = pick_family(root, "Segoe UI", "Noto Sans", "DejaVu Sans",
                              fallback=tkfont.nametofont("TkDefaultFont").actual("family"))
        self.mono = pick_family(root, "Consolas", "DejaVu Sans Mono", "Liberation Mono",
                                fallback=tkfont.nametofont("TkFixedFont").actual("family"))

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
        self.v_reencode = tk.BooleanVar(value=False)
        self.v_quality_on = tk.BooleanVar(value=False)
        self.v_quality = tk.StringVar(value=self.settings["quality"])
        self.v_crop_on = tk.BooleanVar(value=False)
        self.v_crop = {side: tk.StringVar(value=self.settings[f"crop_{side}"]) for side in SIDES}
        self.v_subs = tk.BooleanVar(value=False)
        self.v_recursive = tk.BooleanVar(value=False)
        self.v_output = tk.StringVar(value=self.settings["output_dir"])
        self.v_summary = tk.StringVar(value="Add files or folders to build a batch.")
        self.v_path = tk.StringVar(value="")

        self.build_styles()
        self.build_ui()
        self.check_tools()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self.poll)

    # ------------------------------------------------------------ styling

    def build_styles(self):
        st = ttk.Style()
        # clam: platform themes draw their own scrollbars/checks and ignore colours
        st.theme_use("clam")
        ui = self.ui
        st.configure("TEntry", fieldbackground="white", bordercolor=BORDER,
                     lightcolor=BORDER, darkcolor=BORDER, padding=4, foreground=TEXT)
        st.map("TEntry", fieldbackground=[("disabled", SURFACE)],
               foreground=[("disabled", "#999999")])
        st.configure("TCheckbutton", background="white", foreground=TEXT, font=(ui, 11))
        st.map("TCheckbutton", background=[("active", "white")],
               indicatorcolor=[("selected", PRIMARY), ("!selected", "white")],
               foreground=[("disabled", "#999999")])
        st.configure("Treeview", background="white", fieldbackground="white",
                     foreground=TEXT, rowheight=28, borderwidth=0, font=(ui, 11))
        st.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])   # no focus box
        st.map("Treeview", background=[("selected", SELECT)],
               foreground=[("selected", "white")])
        st.configure("Treeview.Heading", background=SURFACE, foreground=NAVY,
                     font=(ui, 11), relief="flat", padding=(8, 6), borderwidth=0)
        st.map("Treeview.Heading", background=[("active", "#e8eaf0")])
        st.configure("Red.Horizontal.TProgressbar", troughcolor="#eceef2",
                     background=PRIMARY, bordercolor="#eceef2", lightcolor=PRIMARY,
                     darkcolor=PRIMARY, thickness=8)

    def button(self, parent, text, command, primary=True):
        """Flat button: dark red (primary) or white with a border (secondary)."""
        if primary:
            bg, fg, hover, off = PRIMARY, "white", PRIMARY_HOVER, "#ecd0d0"
        else:
            bg, fg, hover, off = "white", PRIMARY, "#f7eaea", "#b8b8b8"
        b = tk.Button(parent, text=text, command=command, bg=bg, fg=fg,
                      activebackground=hover, activeforeground=fg, disabledforeground=off,
                      font=(self.ui, 11), relief=tk.FLAT, borderwidth=0,
                      padx=14, pady=6, cursor="hand2",
                      highlightthickness=0 if primary else 1, highlightbackground=BORDER,
                      highlightcolor=BORDER)
        return b

    def section(self, parent, title, expand=False):
        """Navy heading above a thin-bordered white box. Returns (outer, inner)."""
        outer = tk.Frame(parent, bg="white")
        tk.Label(outer, text=title, font=(self.ui, 12), fg=NAVY, bg="white",
                 anchor="w").pack(fill=tk.X, pady=(0, 4))
        box = tk.Frame(outer, bg="white", highlightthickness=1, highlightbackground=BORDER)
        box.pack(fill=tk.BOTH, expand=expand)
        return outer, box

    # ------------------------------------------------------------ UI

    def build_ui(self):
        main = tk.Frame(self.root, bg="white")
        main.pack(fill=tk.BOTH, expand=True, padx=15, pady=(10, 15))
        ui = self.ui

        head = tk.Frame(main, bg="white")
        head.pack(fill=tk.X, pady=(0, 8))
        tk.Label(head, text="Video Cleanup", font=(ui, 18), fg=PRIMARY, bg="white"
                 ).pack(side=tk.LEFT)
        tk.Label(head, text="remove advertisement chapters without re-encoding",
                 font=(ui, 10), fg=MUTED, bg="white").pack(side=tk.LEFT, padx=(12, 0), pady=(8, 0))
        self.btn_close = self.button(head, "Close", self.on_close)
        self.btn_close.pack(side=tk.RIGHT)

        # -- options ----------------------------------------------------------
        outer, box = self.section(main, "Options for the items you add next")
        outer.pack(fill=tk.X, pady=(0, 10))
        opt = tk.Frame(box, bg="white")
        opt.pack(fill=tk.X, padx=12, pady=8)
        self.cb_keyframe = ttk.Checkbutton(
            opt, text="Keyframe cuts only (no re-encoding; a little ad may remain)",
            variable=self.v_keyframe)
        self.cb_keyframe.grid(row=0, column=0, columnspan=4, sticky="w", pady=2)
        self.start_entry = self.seconds_row(opt, 1, "Skip start", self.v_start_on, self.v_start)
        self.end_entry = self.seconds_row(opt, 2, "Skip end", self.v_end_on, self.v_end)
        ttk.Checkbutton(opt, text="Include subtitles", variable=self.v_subs).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=2)
        ttk.Checkbutton(opt, text="Include subfolders (for folders)",
                        variable=self.v_recursive).grid(
            row=3, column=2, columnspan=2, sticky="w", pady=2)
        opt.columnconfigure(3, weight=1)        # extra width goes to the last column
        crop = tk.Frame(opt, bg="white")
        crop.grid(row=4, column=0, columnspan=4, sticky="w", pady=2)
        self.cb_crop = ttk.Checkbutton(crop, text="Crop (pixels)", variable=self.v_crop_on)
        self.cb_crop.pack(side=tk.LEFT, padx=(0, 8))
        self.crop_entries = []
        for side in SIDES:
            tk.Label(crop, text=side.capitalize(), font=(self.ui, 10), fg=MUTED,
                     bg="white").pack(side=tk.LEFT, padx=(6, 3))
            entry = ttk.Entry(crop, textvariable=self.v_crop[side], width=5, font=(self.ui, 11))
            entry.pack(side=tk.LEFT)
            self.crop_entries.append(entry)
        tk.Label(crop, text="re-encodes the whole video (slow)", font=(self.ui, 10),
                 fg=MUTED, bg="white").pack(side=tk.LEFT, padx=(12, 0))

        enc = tk.Frame(opt, bg="white")
        enc.grid(row=5, column=0, columnspan=4, sticky="w", pady=2)
        self.cb_reencode = ttk.Checkbutton(enc, text="Re-encode the whole video", variable=self.v_reencode)
        self.cb_reencode.pack(side=tk.LEFT, padx=(0, 18))
        self.cb_quality = ttk.Checkbutton(enc, text="Quality (CRF)", variable=self.v_quality_on)
        self.cb_quality.pack(side=tk.LEFT, padx=(0, 6))
        self.quality_entry = ttk.Entry(enc, textvariable=self.v_quality, width=5, font=(self.ui, 11))
        self.quality_entry.pack(side=tk.LEFT)
        tk.Label(enc, text="0-51, lower = better, bigger (default 18)", font=(self.ui, 10), fg=MUTED,
                 bg="white").pack(side=tk.LEFT, padx=(10, 0))

        # -- toolbar ----------------------------------------------------------
        bar = tk.Frame(main, bg="white")
        bar.pack(fill=tk.X, pady=(0, 6))
        self.btn_files = self.button(bar, "Add files…", self.add_files)
        self.btn_files.pack(side=tk.LEFT, padx=(0, 10))
        self.btn_folder = self.button(bar, "Add folder…", self.add_folder)
        self.btn_folder.pack(side=tk.LEFT)
        self.btn_clear = self.button(bar, "Clear list", self.clear_all, primary=False)
        self.btn_clear.pack(side=tk.RIGHT)
        self.btn_remove = self.button(bar, "Remove selected", self.remove_selected, primary=False)
        self.btn_remove.pack(side=tk.RIGHT, padx=(0, 10))

        # -- batch list -------------------------------------------------------
        wrap = tk.Frame(main, bg="white", highlightthickness=1, highlightbackground=BORDER)
        wrap.pack(fill=tk.BOTH, expand=True)
        self.tree = ttk.Treeview(wrap, columns=("file", "options", "status"),
                                 show="headings", selectmode="extended", height=6)
        for col, text, width in (("file", "File", 270), ("options", "Options", 270),
                                 ("status", "Status", 260)):
            self.tree.heading(col, text=text, anchor="w")
            self.tree.column(col, width=width, anchor="w", stretch=col != "options")
        self.tree.tag_configure("done", foreground=GREEN)
        self.tree.tag_configure("failed", foreground=RED)
        self.tree.tag_configure("skipped", foreground=MUTED)
        self.tree.pack(fill=tk.BOTH, expand=True)
        self.tree_sb = ThinScrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=self.tree_sb.set)
        self.empty_label = tk.Label(wrap, bg="white", fg=MUTED, font=(ui, 11),
                                    text="No files yet.\nUse “Add files…” or “Add folder…”.")
        self.empty_label.place(relx=0.5, rely=0.55, anchor="center")
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        tk.Label(main, textvariable=self.v_path, font=(self.mono, 9), fg=MUTED, bg="white",
                 anchor="w").pack(fill=tk.X, pady=(3, 0))

        # -- output folder ----------------------------------------------------
        out = tk.Frame(main, bg="white")
        out.pack(fill=tk.X, pady=(8, 0))
        tk.Label(out, text="Output folder", font=(ui, 11), fg=NAVY,
                 bg="white").pack(side=tk.LEFT, padx=(0, 10))
        ttk.Entry(out, textvariable=self.v_output, font=(ui, 11)).pack(
            side=tk.LEFT, fill=tk.X, expand=True)
        self.btn_browse = self.button(out, "Browse…", self.browse_output, primary=False)
        self.btn_browse.pack(side=tk.LEFT, padx=(10, 0))
        self.btn_beside = self.button(out, "Beside originals", lambda: self.v_output.set(""),
                                      primary=False)
        self.btn_beside.pack(side=tk.LEFT, padx=(10, 0))
        tk.Label(main, text="Empty = save each result next to its original. Existing files "
                 "are never overwritten (a number is added).", font=(ui, 9), fg=MUTED,
                 bg="white", anchor="w").pack(fill=tk.X, pady=(2, 0))

        # -- run --------------------------------------------------------------
        run = tk.Frame(main, bg="white")
        run.pack(fill=tk.X, pady=(12, 6))
        self.btn_start = self.button(run, "Start", self.start)
        self.btn_start.configure(width=10)
        self.btn_start.pack(side=tk.LEFT)
        self.btn_stop = self.button(run, "Stop after current file", self.stop, primary=False)
        self.btn_stop.configure(state="disabled")
        self.btn_stop.pack(side=tk.LEFT, padx=(10, 0))
        self.lbl_summary = tk.Label(run, textvariable=self.v_summary, font=(ui, 11),
                                    fg=PRIMARY, bg="white", anchor="w")
        self.lbl_summary.pack(side=tk.LEFT, padx=16)
        self.progress = ttk.Progressbar(main, mode="determinate",
                                        style="Red.Horizontal.TProgressbar")
        self.progress.pack(fill=tk.X)

        # -- log --------------------------------------------------------------
        outer, box = self.section(main, "Log", expand=True)
        outer.pack(fill=tk.BOTH, expand=True, pady=(12, 0))
        self.log = tk.Text(box, height=7, wrap="word", state="disabled", bg="white",
                           fg=TEXT, relief=tk.FLAT, borderwidth=0, highlightthickness=0,
                           font=(self.mono, 10), padx=8, pady=6)
        self.log.pack(fill=tk.BOTH, expand=True)
        self.log_sb = ThinScrollbar(box, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=self.log_sb.set)
        self.log.tag_configure("done", foreground=GREEN)
        self.log.tag_configure("failed", foreground=RED)
        self.log.tag_configure("warn", foreground=AMBER)
        self.log.tag_configure("file", foreground=NAVY, font=(self.mono, 10))
        self.log.tag_configure("detail", foreground=MUTED)

        for var in (self.v_start_on, self.v_end_on, self.v_crop_on, self.v_quality_on):
            var.trace_add("write", lambda *_: self.sync_entries())
        self.sync_entries()

    def seconds_row(self, parent, row, label, on_var, text_var):
        ttk.Checkbutton(parent, text=label, variable=on_var).grid(
            row=row, column=0, sticky="w", pady=2)
        entry = ttk.Entry(parent, textvariable=text_var, width=6, font=(self.ui, 11))
        entry.grid(row=row, column=1, sticky="w", pady=2, padx=(0, 8))
        tk.Label(parent, text="seconds (cut at the nearest keyframe)", font=(self.ui, 10),
                 fg=MUTED, bg="white").grid(row=row, column=2, columnspan=2, sticky="w")
        return entry

    def sync_entries(self):
        self.start_entry.configure(state="normal" if self.v_start_on.get() else "disabled")
        self.end_entry.configure(state="normal" if self.v_end_on.get() else "disabled")
        self.quality_entry.configure(state="normal" if self.v_quality_on.get() else "disabled")
        for entry in self.crop_entries:
            entry.configure(state="normal" if self.v_crop_on.get() else "disabled")

    def check_tools(self):
        try:
            video_cleanup.check_dependencies(exact=False)
        except video_cleanup.DependencyError as e:
            messagebox.showerror("FFmpeg not found", str(e))
            self.root.after(0, self.root.destroy)
            raise SystemExit(1)
        try:
            video_cleanup.check_dependencies(exact=True)
        except video_cleanup.DependencyError as e:
            messagebox.showwarning("Exact cuts unavailable", str(e))
            self.v_keyframe.set(True)
            self.cb_keyframe.configure(state="disabled")
            self.cb_crop.configure(state="disabled")      # cropping needs the same encoder
            self.cb_reencode.configure(state="disabled")
            self.cb_quality.configure(state="disabled")

    # ------------------------------------------------------------ settings / log

    def save_settings(self):
        self.settings["output_dir"] = self.v_output.get().strip()
        self.settings["skip_start"] = self.v_start.get().strip() or DEFAULTS["skip_start"]
        self.settings["skip_end"] = self.v_end.get().strip() or DEFAULTS["skip_end"]
        self.settings["quality"] = self.v_quality.get().strip() or DEFAULTS["quality"]
        for side in SIDES:
            self.settings[f"crop_{side}"] = self.v_crop[side].get().strip() or "0"
        try:
            SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS_FILE.write_text(json.dumps(self.settings, indent=2))
        except OSError:
            pass

    def log_line(self, text):
        """Append a line, coloured by what it says."""
        low = text.lower()
        if text.startswith("Finished"):
            tag = "failed" if not text.endswith(" 0 failed") else "done"
        elif "failed" in low or "error" in low:
            tag = "failed"
        elif low.lstrip().startswith("->"):
            tag = "done"
        elif "warning" in low or "note:" in low:
            tag = "warn"
        elif text.startswith("    "):
            tag = "detail"
        elif text.startswith(("Finished", "Added")):
            tag = "file"
        else:
            tag = "file"
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n", tag)
        self.log.see("end")
        self.log.configure(state="disabled")

    def set_summary(self, text, color=PRIMARY):
        self.v_summary.set(text)
        self.lbl_summary.configure(fg=color)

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
        crop = dict.fromkeys(SIDES, 0)
        if self.v_crop_on.get():
            try:
                for side in SIDES:
                    crop[side] = int(self.v_crop[side].get().strip() or "0")
                    if crop[side] < 0:
                        raise ValueError
                if not any(crop.values()):
                    raise ValueError
            except ValueError:
                messagebox.showerror("Invalid crop", "Enter whole numbers of pixels (0 or more) "
                                     "for the crop sides, at least one above 0, or untick Crop.")
                return None
        quality = None
        if self.v_quality_on.get():
            try:
                quality = int(self.v_quality.get().strip())
                if not 0 <= quality <= 51:
                    raise ValueError
            except ValueError:
                messagebox.showerror("Invalid quality",
                                     "Quality (CRF) is a whole number from 0 to 51.")
                return None
        return video_cleanup.Options(
            exact=not self.v_keyframe.get(), skip_start=secs[0], skip_end=secs[1],
            subtitles=self.v_subs.get(), reencode=self.v_reencode.get(), quality=quality,
            **{f"crop_{side}": crop[side] for side in SIDES})

    @staticmethod
    def describe(opts, recursive):
        parts = ["keyframe cuts" if not opts.exact else "exact cuts"]
        if opts.skip_start:
            parts.append(f"skip start {opts.skip_start:g}s")
        if opts.skip_end:
            parts.append(f"skip end {opts.skip_end:g}s")
        if opts.reencode and not opts.crop_active:
            parts.append("re-encode all")
        if opts.quality is not None:
            parts.append(f"CRF {opts.quality}")
        if opts.crop_active:
            parts.append(f"crop L{opts.crop_left} R{opts.crop_right} "
                         f"T{opts.crop_top} B{opts.crop_bottom}")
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
        found = video_cleanup.gather_inputs(paths, recursive)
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
                src.name, self.describe(opts, recursive and rel != Path(".")), "Queued"))
            self.items[iid] = {"src": src, "rel": rel, "opts": replace(opts)}
            added += 1
        self.log_line(f"Added {added} file(s)" + (f" ({len(found) - added} already queued)"
                                                  if added < len(found) else ""))
        self.update_summary()

    def on_select(self, _event=None):
        sel = self.tree.selection()
        if len(sel) == 1 and sel[0] in self.items:
            self.v_path.set(str(self.items[sel[0]]["src"]))
        else:
            self.v_path.set(f"{len(sel)} selected" if sel else "")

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
        self.set_summary(f"{pending} file(s) waiting" if self.items
                         else "Add files or folders to build a batch.", PRIMARY)
        if self.items:
            self.empty_label.place_forget()
        else:
            self.empty_label.place(relx=0.5, rely=0.55, anchor="center")
        self.on_select()

    def is_pending(self, iid):
        status = self.tree.set(iid, "status")
        return status in PENDING or status.startswith("Failed")

    # ------------------------------------------------------------ running

    def set_running(self, running):
        self.running = running
        idle = "disabled" if running else "normal"
        for b in (self.btn_files, self.btn_folder, self.btn_remove, self.btn_clear,
                  self.btn_start, self.btn_browse, self.btn_beside):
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
        self.set_summary(f"Working… 0 of {len(todo)}")

    def stop(self):
        self.stop_event.set()
        self.btn_stop.configure(state="disabled")
        self.set_summary("Stopping after the current file…")

    def worker(self, batch, outroot):
        """Runs in a background thread; talks to the UI only through the queue."""
        for iid, item in batch:
            if self.stop_event.is_set():
                self.q.put(("status", iid, "Cancelled", None))
                continue
            self.q.put(("status", iid, "Running…", None))
            outdir = outroot / item["rel"] if outroot else item["src"].parent
            last_pct = [-1]

            def report(fraction, iid=iid, last=last_pct):     # cropping takes minutes
                pct = int(fraction * 100)
                if pct != last[0]:
                    last[0] = pct
                    self.q.put(("status", iid, f"Running… {pct}%", None))

            try:
                kind, detail = video_cleanup.process(item["src"], outdir, item["opts"],
                                                     log=lambda m: self.q.put(("log", m)),
                                                     progress=report)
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
                        self.set_summary(f"Working… {done} of {self.batch_size}")
                elif msg[0] == "finished":
                    self.finish()
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def finish(self):
        self.set_running(False)
        c = self.counts
        stopped = " (stopped early)" if self.stop_event.is_set() else ""
        text = (f"Finished{stopped}: {c['done']} done, {c['skipped']} skipped, "
                f"{c['failed']} failed")
        self.set_summary(text, RED if c["failed"] else GREEN)
        self.log_line(text)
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
    if platform.system() == "Windows":              # sharp text/icons on high-DPI screens
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
