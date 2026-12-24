#!/usr/bin/env python3
"""Small Tk front end for video_cleanup.py: build a batch of video files / folders, then
remove their advertisement chapters in a background thread.

The look (white panels, dark-red flat buttons, navy headings, thin auto-hiding
scrollbars, clam theme) follows the mk_ssh project.
"""
import json
import math
import os
import platform
import queue
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import wave
from dataclasses import asdict, fields, replace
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
# the unfinished batch list, kept between sessions (next to the settings)
BATCH_FILE = (SETTINGS_FILE.with_name("batch.json") if sys.platform == "win32"
              else Path.home() / ".video_cleanup_batch.json")
LEGACY_SETTINGS_FILE = Path.home() / ".strip_ads_gui.json"     # from before the rename
SIDES = ("left", "right", "top", "bottom")
DEFAULTS = {"input_dir": "", "output_dir": "", "skip_start": "5", "skip_end": "5", "quality": "18", "codec": "H.264", "preset": "default", "max_height": "720", "chime": False, "quit_after": False, "hardware": False, "detect_unmarked": False, "remember_ads": True, "format": "mp4",
            **{f"crop_{side}": "0" for side in SIDES}}
FORMAT_LABELS = {"mp4": "MP4", "mkv": "MKV", "auto": "Same as source"}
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
        return {**DEFAULTS, **{k: bool(v) if isinstance(DEFAULTS[k], bool) else str(v)
                               for k, v in data.items() if k in DEFAULTS}}
    except (OSError, ValueError):
        return dict(DEFAULTS)


def load_dnd(root):
    """Load the drag-and-drop extension (tkdnd) if there is one: the tkinterdnd2 package,
    which the Windows build carries, or the system's tkdnd (the Debian package of that
    name). Returns False when neither is installed; the program works without it."""
    try:
        from tkinterdnd2 import TkinterDnD
        TkinterDnD._require(root)
        return True
    except Exception:
        pass
    try:
        root.tk.call("package", "require", "tkdnd")
        return True
    except tk.TclError:
        return False


def make_chime(path):
    """Write a short two-note chime (a WAV file) so no system sound files are needed."""
    rate, frames = 22050, bytearray()
    for freq, length in ((880.0, 0.20), (1318.5, 0.55)):
        n = int(rate * length)
        for i in range(n):
            decay = math.exp(-4.5 * i / n)
            attack = min(1.0, i / (rate * 0.01))
            frames += struct.pack("<h", int(9000 * attack * decay
                                            * math.sin(2 * math.pi * freq * i / rate)))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))


_chime_file = None


def play_chime(root):
    """Play the chime without blocking; falls back to the terminal bell. Returns True if a
    sound was started."""
    global _chime_file
    try:
        if _chime_file is None or not Path(_chime_file).exists():
            _chime_file = Path(tempfile.gettempdir()) / "video_cleanup_chime.wav"
            make_chime(_chime_file)
        path = str(_chime_file)
        if sys.platform == "win32":
            import winsound
            winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC)
            return True
        players = ([["afplay"]] if sys.platform == "darwin"
                   else [["paplay"], ["pw-play"], ["aplay", "-q"]])
        for cmd in players:
            if shutil.which(cmd[0]):
                subprocess.Popen([*cmd, path], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True
    except Exception:
        pass
    root.bell()
    return False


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


class OptionsPanel:
    """The option widgets (cuts, crop, size, codec ...) for one set of options. The main window
    has one for the items added next; the job dialog has one for the job being changed.
    dvd=True shows what applies to a DVD title: no ad, skip or subtitle rows, but the
    deinterlace and audio track choices."""

    def __init__(self, app, parent, dvd=False, show_recursive=False, on_preview=None):
        self.app, self.dvd = app, dvd
        d, ui = app.settings, app.ui
        self.v_remove_ads = tk.BooleanVar(value=True)
        self.v_keyframe = tk.BooleanVar(value=False)
        self.v_start_on = tk.BooleanVar(value=False)
        self.v_end_on = tk.BooleanVar(value=False)
        self.v_start = tk.StringVar(value=d["skip_start"])
        self.v_end = tk.StringVar(value=d["skip_end"])
        self.v_reencode = tk.BooleanVar(value=False)
        self.v_quality_on = tk.BooleanVar(value=False)
        self.v_quality = tk.StringVar(value=d["quality"])
        self.v_codec = tk.StringVar(value=d["codec"])
        self.v_preset = tk.StringVar(value=d["preset"])
        self.v_scale_on = tk.BooleanVar(value=False)
        self.v_maxh = tk.StringVar(value=d["max_height"])
        self.v_auto = tk.BooleanVar(value=False)
        self.v_crop_on = tk.BooleanVar(value=False)
        self.v_crop = {side: tk.StringVar(value=d[f"crop_{side}"]) for side in SIDES}
        self.v_subs = tk.BooleanVar(value=False)
        self.v_recursive = tk.BooleanVar(value=False)
        self.v_hw = tk.BooleanVar(value=bool(d.get("hardware", False)))
        self.v_format = tk.StringVar(value=FORMAT_LABELS.get(d.get("format", "mp4"), "MP4"))
        self.v_deint = tk.StringVar(value="Auto")
        self.v_audio = tk.StringVar(value="All tracks")
        self.cb_keyframe = self.cb_reencode = self.btn_preview = None

        self.frame = opt = tk.Frame(parent, bg="white")
        row = 0
        if not dvd:
            ttk.Checkbutton(opt, text="Remove ads (the advertisement chapters)",
                            variable=self.v_remove_ads).grid(
                row=0, column=0, columnspan=4, sticky="w", pady=2)
            self.cb_keyframe = ttk.Checkbutton(
                opt, text="Keyframe cuts only (no re-encoding; a little ad may remain)",
                variable=self.v_keyframe)
            self.cb_keyframe.grid(row=1, column=0, columnspan=4, sticky="w", pady=2)
            self.start_entry = self.seconds_row(opt, 2, "Skip start", self.v_start_on,
                                                self.v_start)
            self.end_entry = self.seconds_row(opt, 3, "Skip end", self.v_end_on, self.v_end)
            ttk.Checkbutton(opt, text="Include subtitles", variable=self.v_subs).grid(
                row=4, column=0, columnspan=2, sticky="w", pady=2)
            if show_recursive:
                ttk.Checkbutton(opt, text="Include subfolders (for folders)",
                                variable=self.v_recursive).grid(
                    row=4, column=2, columnspan=2, sticky="w", pady=2)
            row = 5
        opt.columnconfigure(3, weight=1)        # extra width goes to the last column
        crop = tk.Frame(opt, bg="white")
        crop.grid(row=row, column=0, columnspan=4, sticky="w", pady=2)
        self.cb_crop = ttk.Checkbutton(crop, text="Crop (pixels)", variable=self.v_crop_on)
        self.cb_crop.pack(side=tk.LEFT, padx=(0, 8))
        self.crop_entries = []
        for side in SIDES:
            tk.Label(crop, text=side.capitalize(), font=(ui, 10), fg=MUTED,
                     bg="white").pack(side=tk.LEFT, padx=(6, 3))
            entry = ttk.Entry(crop, textvariable=self.v_crop[side], width=5, font=(ui, 11))
            entry.pack(side=tk.LEFT)
            self.crop_entries.append(entry)
        self.cb_auto = ttk.Checkbutton(crop, text="Auto-detect", variable=self.v_auto)
        self.cb_auto.pack(side=tk.LEFT, padx=(14, 8))
        if on_preview:
            self.btn_preview = app.button(crop, "Preview…", on_preview, primary=False)
            self.btn_preview.configure(padx=10, pady=2)
            self.btn_preview.pack(side=tk.LEFT)

        enc = tk.Frame(opt, bg="white")
        enc.grid(row=row + 1, column=0, columnspan=4, sticky="w", pady=2)
        if not dvd:
            self.cb_reencode = ttk.Checkbutton(enc, text="Re-encode the whole video",
                                               variable=self.v_reencode)
            self.cb_reencode.pack(side=tk.LEFT, padx=(0, 14))
        self.cb_scale = ttk.Checkbutton(enc, text="Max height", variable=self.v_scale_on)
        self.cb_scale.pack(side=tk.LEFT, padx=(0, 6))
        self.scale_entry = ttk.Entry(enc, textvariable=self.v_maxh, width=6, font=(ui, 11))
        self.scale_entry.pack(side=tk.LEFT)
        tk.Label(enc, text="pixels." if dvd else
                 "pixels. Crop, scale and H.265 all re-encode the whole video (slow)",
                 font=(ui, 10), fg=MUTED, bg="white").pack(side=tk.LEFT, padx=(8, 0))

        enc2 = tk.Frame(opt, bg="white")
        enc2.grid(row=row + 2, column=0, columnspan=4, sticky="w", pady=2)
        tk.Label(enc2, text="Codec", font=(ui, 11), fg=TEXT, bg="white").pack(side=tk.LEFT)
        self.codec_box = ttk.Combobox(enc2, textvariable=self.v_codec, state="readonly",
                                      values=("H.264", "H.265"), width=7, font=(ui, 11))
        self.codec_box.pack(side=tk.LEFT, padx=(6, 16))
        tk.Label(enc2, text="Preset", font=(ui, 11), fg=TEXT, bg="white").pack(side=tk.LEFT)
        self.preset_box = ttk.Combobox(enc2, textvariable=self.v_preset, state="readonly",
                                       values=("default", *video_cleanup.PRESETS), width=10,
                                       font=(ui, 11))
        self.preset_box.pack(side=tk.LEFT, padx=(6, 16))
        self.cb_quality = ttk.Checkbutton(enc2, text="Quality (CRF)", variable=self.v_quality_on)
        self.cb_quality.pack(side=tk.LEFT, padx=(0, 6))
        self.quality_entry = ttk.Entry(enc2, textvariable=self.v_quality, width=5,
                                       font=(ui, 11))
        self.quality_entry.pack(side=tk.LEFT)
        tk.Label(enc2, text="0-51, lower = better, bigger", font=(ui, 10), fg=MUTED,
                 bg="white").pack(side=tk.LEFT, padx=(8, 0))
        fmtrow = tk.Frame(opt, bg="white")
        fmtrow.grid(row=row + 3, column=0, columnspan=4, sticky="w", pady=2)
        tk.Label(fmtrow, text="Output format", font=(ui, 11), fg=TEXT, bg="white").pack(
            side=tk.LEFT)
        ttk.Combobox(fmtrow, textvariable=self.v_format, state="readonly", font=(ui, 11),
                     width=14, values=(["MP4", "MKV"] if dvd else list(FORMAT_LABELS.values()))
                     ).pack(side=tk.LEFT, padx=(6, 12))
        if dvd:
            ttk.Checkbutton(fmtrow, text="Include subtitles", variable=self.v_subs).pack(
                side=tk.LEFT, padx=(0, 8))
        tk.Label(fmtrow, text="MKV keeps DVD and Blu-ray picture subtitles and DTS audio" if not dvd
                 else "subtitles need MKV (they are pictures)", font=(ui, 10), fg=MUTED,
                 bg="white").pack(side=tk.LEFT)
        hwrow = tk.Frame(opt, bg="white")
        hwrow.grid(row=row + 4, column=0, columnspan=4, sticky="w", pady=2)
        self.cb_hw = ttk.Checkbutton(hwrow, text="Use the graphics card (NVIDIA) to re-encode",
                                     variable=self.v_hw)
        self.cb_hw.pack(side=tk.LEFT, padx=(0, 8))
        self.hw_note = tk.Label(hwrow, text="much faster, slightly larger files; cuts next to "
                                "ads still use the CPU", font=(ui, 10), fg=MUTED, bg="white")
        self.hw_note.pack(side=tk.LEFT)
        if dvd:
            disc = tk.Frame(opt, bg="white")
            disc.grid(row=row + 5, column=0, columnspan=4, sticky="w", pady=2)
            tk.Label(disc, text="Audio", font=(ui, 11), fg=TEXT, bg="white").pack(side=tk.LEFT)
            ttk.Combobox(disc, textvariable=self.v_audio, state="readonly", width=11,
                         font=(ui, 11),
                         values=["All tracks"] + [f"Track {k}" for k in range(1, 10)]
                         ).pack(side=tk.LEFT, padx=(6, 16))
            tk.Label(disc, text="Deinterlace", font=(ui, 11), fg=TEXT, bg="white").pack(
                side=tk.LEFT)
            ttk.Combobox(disc, textvariable=self.v_deint, state="readonly", width=8,
                         font=(ui, 11), values=("Auto", "Always", "Off")
                         ).pack(side=tk.LEFT, padx=(6, 0))

        for var in (self.v_start_on, self.v_end_on, self.v_crop_on, self.v_quality_on,
                    self.v_auto, self.v_scale_on):
            var.trace_add("write", lambda *_: self.sync())
        self.sync()

    def seconds_row(self, parent, row, label, on_var, text_var):
        ttk.Checkbutton(parent, text=label, variable=on_var).grid(
            row=row, column=0, sticky="w", pady=2)
        entry = ttk.Entry(parent, textvariable=text_var, width=6, font=(self.app.ui, 11))
        entry.grid(row=row, column=1, sticky="w", pady=2, padx=(0, 8))
        tk.Label(parent, text="seconds (cut at the nearest keyframe)", font=(self.app.ui, 10),
                 fg=MUTED, bg="white").grid(row=row, column=2, columnspan=2, sticky="w")
        return entry

    def sync(self):
        """Grey out the entry fields whose box is not ticked."""
        if not self.dvd:
            self.start_entry.configure(state="normal" if self.v_start_on.get() else "disabled")
            self.end_entry.configure(state="normal" if self.v_end_on.get() else "disabled")
        self.quality_entry.configure(state="normal" if self.v_quality_on.get() else "disabled")
        manual = self.v_crop_on.get() and not self.v_auto.get()
        for entry in self.crop_entries:
            entry.configure(state="normal" if manual else "disabled")
        self.scale_entry.configure(state="normal" if self.v_scale_on.get() else "disabled")

    def format_key(self):
        """"mp4", "mkv" or "auto" for the Output format box."""
        return {v: k for k, v in FORMAT_LABELS.items()}.get(self.v_format.get(), "mp4")

    def apply_capabilities(self, exact, hevc, hardware=True):
        """Disable what this ffmpeg can't do (re-encoding needs the libx264 encoder)."""
        if not hardware or not exact:
            self.v_hw.set(False)
            self.cb_hw.configure(state="disabled")
            self.hw_note.configure(text="no usable NVIDIA encoder was found" if exact
                                   else "needs the libx264 encoder")
        if not exact:
            self.v_keyframe.set(True)
            for w in (self.cb_keyframe, self.cb_crop, self.cb_auto, self.btn_preview,
                      self.cb_reencode, self.cb_scale, self.cb_quality, self.codec_box,
                      self.preset_box):
                if w is not None:
                    w.configure(state="disabled")
        elif not hevc:
            self.v_codec.set("H.264")
            self.codec_box.configure(values=("H.264",), state="disabled")

    def load(self, opts):
        """Show the settings of an Options object."""
        self.v_remove_ads.set(opts.remove_ads)
        self.v_keyframe.set(not opts.exact)
        self.v_start_on.set(opts.skip_start > 0)
        if opts.skip_start > 0:
            self.v_start.set(f"{opts.skip_start:g}")
        self.v_end_on.set(opts.skip_end > 0)
        if opts.skip_end > 0:
            self.v_end.set(f"{opts.skip_end:g}")
        self.v_subs.set(opts.subtitles)
        if self.cb_hw.cget("state") != "disabled":
            self.v_hw.set(opts.hardware != "off")
        self.v_format.set(FORMAT_LABELS.get(opts.format, "MP4"))
        self.v_reencode.set(opts.reencode)
        self.v_quality_on.set(opts.quality is not None)
        if opts.quality is not None:
            self.v_quality.set(str(opts.quality))
        self.v_codec.set("H.265" if opts.codec == "h265" else "H.264")
        self.v_preset.set(opts.preset or "default")
        self.v_scale_on.set(opts.max_height > 0)
        if opts.max_height > 0:
            self.v_maxh.set(str(opts.max_height))
        self.v_auto.set(opts.auto_crop)
        self.v_crop_on.set(opts.crop_active or opts.auto_crop)
        for side in SIDES:
            self.v_crop[side].set(str(getattr(opts, f"crop_{side}")))
        self.v_deint.set(opts.deinterlace.capitalize())
        self.v_audio.set(f"Track {opts.dvd_audio}" if opts.dvd_audio else "All tracks")
        self.sync()

    def options(self, base=None, parent=None):
        """Options from the panel, or None (after telling the user) if a value is invalid.
        base: an Options whose other fields (such as the output name) are kept."""
        parent = parent or self.app.root

        def bad(title, text):
            messagebox.showerror(title, text, parent=parent)
        secs = []
        for on, var, name in ((self.v_start_on, self.v_start, "start"),
                              (self.v_end_on, self.v_end, "end")):
            if self.dvd or not on.get():
                secs.append(0.0)
                continue
            try:
                value = float(var.get())
                if value <= 0:
                    raise ValueError
            except ValueError:
                bad("Invalid seconds",
                    f"Enter a number of seconds greater than 0 for skip {name}.")
                return None
            secs.append(value)
        crop = dict.fromkeys(SIDES, 0)
        if self.v_crop_on.get() and not self.v_auto.get():
            try:
                for side in SIDES:
                    crop[side] = int(self.v_crop[side].get().strip() or "0")
                    if crop[side] < 0:
                        raise ValueError
                if not any(crop.values()):
                    raise ValueError
            except ValueError:
                bad("Invalid crop", "Enter whole numbers of pixels (0 or more) "
                    "for the crop sides, at least one above 0, or untick Crop.")
                return None
        quality = None
        if self.v_quality_on.get():
            try:
                quality = int(self.v_quality.get().strip())
                if not 0 <= quality <= 51:
                    raise ValueError
            except ValueError:
                bad("Invalid quality", "Quality (CRF) is a whole number from 0 to 51.")
                return None
        max_height = 0
        if self.v_scale_on.get():
            try:
                max_height = int(self.v_maxh.get().strip())
                if max_height < 16:
                    raise ValueError
            except ValueError:
                bad("Invalid height", "Max height is a whole number of pixels (16 or more).")
                return None
        preset = self.v_preset.get()
        fields = dict(
            skip_start=secs[0], skip_end=secs[1], quality=quality,
            preset=None if preset == "default" else preset,
            codec="h265" if self.v_codec.get() == "H.265" else "h264",
            max_height=max_height, auto_crop=self.v_auto.get(),
            hardware="auto" if self.v_hw.get() else "off", format=self.format_key(),
            **{f"crop_{side}": crop[side] for side in SIDES})
        if self.dvd:
            fields.update(deinterlace=self.v_deint.get().lower(), subtitles=self.v_subs.get(),
                          dvd_audio=0 if self.v_audio.get() == "All tracks"
                          else int(self.v_audio.get().split()[-1]))
        else:
            fields.update(remove_ads=self.v_remove_ads.get(), exact=not self.v_keyframe.get(),
                          subtitles=self.v_subs.get(), reencode=self.v_reencode.get())
        return replace(base, **fields) if base else video_cleanup.Options(**fields)


class JobDialog:
    """The options of one waiting job: the same ones as the main window, plus the name of the
    output file. They can change until the job starts; a job that is already running or
    finished can't be changed."""

    def __init__(self, app, iid):
        self.app, self.iid = app, iid
        self.item = app.items[iid]
        dvd = bool(self.item.get("title"))
        ui = app.ui
        self.win = win = tk.Toplevel(app.root)
        win.title("Job options")
        win.configure(bg="white")
        win.transient(app.root)
        main = tk.Frame(win, bg="white")
        main.pack(fill=tk.BOTH, expand=True, padx=15, pady=(10, 15))
        head = tk.Frame(main, bg="white")
        head.pack(fill=tk.X, pady=(0, 6))
        title = app.tree.set(iid, "file")
        tk.Label(head, text=title if len(title) < 56 else title[:53] + "…", font=(ui, 14),
                 fg=PRIMARY, bg="white", anchor="w").pack(side=tk.LEFT)
        app.button(head, "Close", win.destroy, primary=False).pack(side=tk.RIGHT)
        foot = tk.Frame(main, bg="white")
        foot.pack(side=tk.BOTTOM, fill=tk.X, pady=(10, 0))
        app.button(foot, "Save changes", self.save).pack(side=tk.RIGHT)
        app.button(foot, "Use the main window's options", self.use_main,
                   primary=False).pack(side=tk.RIGHT, padx=8)

        self.marks = self.item["opts"].marks
        if not dvd:
            outer, box = app.section(main, "Ad marks")
            outer.pack(fill=tk.X, pady=(0, 8))
            row = tk.Frame(box, bg="white")
            row.pack(fill=tk.X, padx=12, pady=8)
            app.button(row, "Review ad breaks…", self.review, primary=False).pack(
                side=tk.RIGHT, anchor="n", padx=(10, 0))
            self.btn_find = app.button(row, "Find ads", self.find_ads, primary=False)
            self.btn_find.pack(side=tk.RIGHT, anchor="n", padx=(10, 0))
            self.marks_label = tk.Label(row, font=(ui, 10), bg="white", anchor="w",
                                        justify="left", wraplength=500)
            self.marks_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
            self.show_marks()
        outer, box = app.section(main, "Options for this job")
        outer.pack(fill=tk.X, pady=(0, 8))
        self.panel = OptionsPanel(app, box, dvd=dvd, on_preview=None if dvd else self.preview)
        self.panel.frame.pack(fill=tk.X, padx=12, pady=8)
        self.panel.load(self.item["opts"])
        self.panel.apply_capabilities(**app.caps)

        outer, box = app.section(main, "Output file name")
        outer.pack(fill=tk.X)
        row = tk.Frame(box, bg="white")
        row.pack(fill=tk.X, padx=12, pady=(8, 0))
        self.v_name = tk.StringVar(value=self.item["opts"].output_name)
        entry = ttk.Entry(row, textvariable=self.v_name, font=(ui, 11))
        entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.ext_label = tk.Label(row, text=".mp4", font=(ui, 11), fg=MUTED, bg="white")
        self.ext_label.pack(side=tk.LEFT, padx=(4, 0))
        self.msg = tk.Label(box, text="", font=(ui, 10), fg=RED, bg="white", anchor="w")
        self.msg.pack(fill=tk.X, padx=12, pady=(3, 0))
        self.hint = tk.Label(box, font=(ui, 9), fg=MUTED, bg="white", anchor="w",
                             wraplength=640, justify="left")
        self.hint.pack(fill=tk.X, padx=12, pady=(0, 8))
        self.panel.v_format.trace_add("write", lambda *_: self.show_ext())
        self.panel.v_subs.trace_add("write", lambda *_: self.show_ext())
        self.show_ext()
        win.bind("<Escape>", lambda _e: win.destroy())
        win.update_idletasks()
        win.minsize(win.winfo_reqwidth(), win.winfo_reqheight())

    def find_ads(self):
        if self.item.get("detect"):
            self.app.stop_detect(self.iid)
        else:
            self.app.queue_detect(self.iid)

    def show_marks(self):
        self.btn_find.configure(text="Stop looking" if self.item.get("detect") else
                                "Find ads (minutes)")
        if self.marks is not None:
            n = len(self.marks)
            text = (f"{n} ad break{'s' if n != 1 else ''} chosen by you "
                    f"({sum(b - a for a, b in self.marks):.0f} s removed); the file's own "
                    "ad chapters are not used." if n else
                    "No ad breaks: nothing will be removed (your choice).")
            self.marks_label.configure(text=text, fg=NAVY)
        else:
            text, warn = self.app.marks_report(self.iid)
            self.marks_label.configure(text=text or "Not checked.", fg=AMBER if warn else MUTED)

    def review(self):
        item = self.item
        try:
            hint = ""
            if self.marks is not None:
                start = self.marks
            elif item.get("detected") is not None:
                start = item["detected"]
                hint = ("Found by looking through the file: a guess. Check the frames at each "
                        "edge before using it.")
            else:
                rx = re.compile(item["opts"].pattern, re.I)
                chapters, _ = video_cleanup.get_chapters(item["src"])
                start = video_cleanup.ad_spans(chapters, lambda t: bool(rx.search(t)))
            if self.marks is None and item.get("known"):
                combined = video_cleanup.combine_breaks(start, item["known"])
                if combined != [list(map(float, b)) for b in start]:
                    start = combined
                    hint = (hint + " " if hint else "") + (
                        "Includes ads remembered from other files (their edges are good to "
                        "about a second).")
            ReviewDialog(self.app, item["src"], start, item["opts"].pattern,
                         self.set_marks, self.win, hint)
        except (video_cleanup.ProcessingError, re.error) as e:
            messagebox.showerror("Review ad breaks", str(e), parent=self.win)

    def set_marks(self, spans):
        self.marks = spans
        self.show_marks()

    def show_ext(self):
        """The file type after the name, and the example in the hint, follow the format."""
        item = self.item
        ext = video_cleanup.output_format(self.panel.format_key(), item["src"],
                                          disc=bool(item.get("title")),
                                          subtitles=self.panel.v_subs.get())
        self.ext_label.configure(text=f".{ext}")
        if item.get("title"):
            example = f"{video_cleanup.dvd_name(item['src'])} - title {item['title']:02d}.{ext}"
        else:
            example = f"{Path(item['src']).stem} (no ads).{ext}"
        self.hint.configure(text=f"Leave it empty for the automatic name, such as “{example}”. "
                            "An existing file is never overwritten; a number is added instead.")

    def preview(self):
        try:
            CropPreview(self.app, self.item["src"], panel=self.panel)
        except video_cleanup.ProcessingError as e:
            messagebox.showerror("Preview failed", str(e), parent=self.win)

    def use_main(self):
        """Copy the main window's current options into this job (its name stays)."""
        opts = self.app.panel.options(base=self.item["opts"], parent=self.win)
        if opts is not None:
            self.panel.load(opts)

    def save(self):
        app, iid = self.app, self.iid
        if iid not in app.items or not app.tree.exists(iid):
            self.win.destroy()
            return
        if not app.is_pending(iid):                 # the batch may have reached it meanwhile
            messagebox.showinfo("Job options", "This job has already started and can no "
                                "longer be changed.", parent=self.win)
            return
        opts = self.panel.options(base=self.item["opts"], parent=self.win)
        if opts is None:
            return
        try:
            name = video_cleanup.clean_output_name(self.v_name.get())
        except ValueError as e:
            self.msg.configure(text=str(e))
            return
        app.set_job_options(iid, replace(opts, output_name=name, marks=self.marks))
        self.win.destroy()


class App:
    def __init__(self, root):
        self.root = root
        root.title("Video Cleanup")
        # fit small laptop screens (e.g. 1366x768) as well as big ones
        height = min(1010, max(560, root.winfo_screenheight() - 90))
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
        self.job_dialog = None
        self.stop_event = threading.Event()
        self.cancel_event = threading.Event()        # also stops the file being made
        self.weights, self.cur_frac = {}, None
        self.t0 = self.done_w = self.total_w = 0
        self.quit_when_done = False
        self.counts = {"done": 0, "skipped": 0, "failed": 0}
        self.batch_size = 0

        self.v_chime = tk.BooleanVar(value=bool(self.settings["chime"]))
        self.v_detect = tk.BooleanVar(value=bool(self.settings["detect_unmarked"]))
        self.v_remember = tk.BooleanVar(value=bool(self.settings["remember_ads"]))
        self.remember_now = False
        self.v_quit_after = tk.BooleanVar(value=bool(self.settings["quit_after"]))
        self.caps = {"exact": True, "hevc": True, "hardware": True}   # what this ffmpeg can do
        self.v_output = tk.StringVar(value=self.settings["output_dir"])
        self.v_summary = tk.StringVar(value="Add files or folders to build a batch.")
        self.v_path = tk.StringVar(value="")

        self.build_styles()
        self.dnd = load_dnd(root)
        self.build_ui()
        if self.dnd:
            self.enable_drop()
        self.check_tools()
        self.restore_batch()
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
        st.configure("TCombobox", fieldbackground="white", background="white",
                     bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER,
                     arrowcolor=PRIMARY, padding=4, foreground=TEXT)
        st.map("TCombobox", fieldbackground=[("readonly", "white"), ("disabled", SURFACE)],
               foreground=[("disabled", "#999999")], selectbackground=[("readonly", "white")],
               selectforeground=[("readonly", TEXT)])
        self.root.option_add("*TCombobox*Listbox.font", (ui, 11))
        self.root.option_add("*TCombobox*Listbox.selectBackground", SELECT)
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
        tk.Label(head, text=f"version {video_cleanup.__version__}", font=(ui, 10), fg=MUTED,
                 bg="white").pack(side=tk.LEFT, padx=(12, 0), pady=(8, 0))
        self.btn_close = self.button(head, "Close", self.on_close)
        self.btn_close.pack(side=tk.RIGHT)

        # -- options ----------------------------------------------------------
        outer, box = self.section(main, "Options for the items you add next")
        outer.pack(fill=tk.X, pady=(0, 10))
        self.panel = OptionsPanel(self, box, show_recursive=True, on_preview=self.open_preview)
        self.panel.frame.pack(fill=tk.X, padx=12, pady=8)

        # -- toolbar ----------------------------------------------------------
        bar = tk.Frame(main, bg="white")
        bar.pack(fill=tk.X, pady=(0, 6))
        self.btn_files = self.button(bar, "Add files…", self.add_files)
        self.btn_files.pack(side=tk.LEFT, padx=(0, 10))
        self.btn_folder = self.button(bar, "Add folder…", self.add_folder)
        self.btn_folder.pack(side=tk.LEFT, padx=(0, 10))
        self.btn_dvd = self.button(bar, "Add DVD…", self.add_dvd)
        self.btn_dvd.pack(side=tk.LEFT)
        self.btn_clear = self.button(bar, "Clear list", self.clear_all, primary=False)
        self.btn_clear.pack(side=tk.RIGHT)
        self.btn_remove = self.button(bar, "Remove selected", self.remove_selected, primary=False)
        self.btn_remove.pack(side=tk.RIGHT, padx=(0, 10))

        # -- batch list -------------------------------------------------------
        wrap = tk.Frame(main, bg="white", highlightthickness=1, highlightbackground=BORDER)
        wrap.pack(fill=tk.BOTH, expand=True)
        self.list_frame = wrap
        self.tree = ttk.Treeview(wrap, columns=("file", "options", "status", "marks"),
                                 displaycolumns=("file", "options", "marks", "status"),
                                 show="headings", selectmode="extended", height=4)
        for col, text, width in (("file", "File", 240), ("options", "Options", 260),
                                 ("marks", "Ad marks", 170), ("status", "Status", 170)):
            self.tree.heading(col, text=text, anchor="w")
            self.tree.column(col, width=width, anchor="w", stretch=col != "options")
        self.tree.tag_configure("done", foreground=GREEN)
        self.tree.tag_configure("failed", foreground=RED)
        self.tree.tag_configure("skipped", foreground=MUTED)
        self.tree.tag_configure("warn", foreground=AMBER)
        self.tree.pack(fill=tk.BOTH, expand=True)
        self.tree_sb = ThinScrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=self.tree_sb.set)
        self.empty_label = tk.Label(wrap, bg="white", fg=MUTED, font=(ui, 11),
                                    text="No files yet.\nUse “Add files…”, “Add folder…” or “Add DVD…”"
                                    + (",\nor drop files, folders or a DVD image here." if self.dnd
                                       else "."))
        self.empty_label.place(relx=0.5, rely=0.55, anchor="center")
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.tree.bind("<ButtonRelease-1>", self.row_clicked)
        under = tk.Frame(main, bg="white")
        under.pack(fill=tk.X, pady=(3, 0))
        ttk.Checkbutton(under, text="Look for ads in files without marks (several minutes each)",
                        variable=self.v_detect).pack(side=tk.RIGHT)
        tk.Label(under, textvariable=self.v_path, font=(self.mono, 9), fg=MUTED, bg="white",
                 anchor="w").pack(side=tk.LEFT, fill=tk.X, expand=True)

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
        self.btn_cancel = self.button(run, "Stop now", self.cancel_now, primary=False)
        self.btn_cancel.configure(state="disabled")
        self.btn_cancel.pack(side=tk.LEFT, padx=(10, 0))
        self.lbl_summary = tk.Label(run, textvariable=self.v_summary, font=(ui, 11),
                                    fg=PRIMARY, bg="white", anchor="w")
        self.lbl_summary.pack(side=tk.LEFT, padx=16)
        after = tk.Frame(main, bg="white")
        after.pack(fill=tk.X, pady=(6, 6))
        tk.Label(after, text="When the batch finishes:", font=(ui, 10), fg=MUTED,
                 bg="white").pack(side=tk.LEFT, padx=(0, 10))
        ttk.Checkbutton(after, text="Play a chime", variable=self.v_chime).pack(
            side=tk.LEFT, padx=(0, 16))
        ttk.Checkbutton(after, text="Quit the program (only if nothing failed)",
                        variable=self.v_quit_after).pack(side=tk.LEFT)
        ttk.Checkbutton(after, text="Remember the ads that were cut",
                        variable=self.v_remember).pack(side=tk.RIGHT)
        self.progress = ttk.Progressbar(main, mode="determinate",
                                        style="Red.Horizontal.TProgressbar")
        self.progress.pack(fill=tk.X)

        # -- log --------------------------------------------------------------
        outer, box = self.section(main, "Log", expand=True)
        outer.pack(fill=tk.BOTH, expand=True, pady=(12, 0))
        self.log = tk.Text(box, height=5, wrap="word", state="disabled", bg="white",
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
            self.caps["exact"] = False               # re-encoding needs the same encoder
        else:
            try:
                video_cleanup.check_dependencies(exact=False, hevc=True)
            except video_cleanup.DependencyError as e:
                messagebox.showwarning("H.265 unavailable", str(e))
                self.caps["hevc"] = False
        self.panel.apply_capabilities(**self.caps)
        self.probe_hardware()

    # ------------------------------------------------------------ checking the ad marks

    def queue_marks(self, iid):
        """Start checking the ad marks of a file row against its picture and sound (in the
        background, one file at a time). The result shows in the row's "Ad marks" column."""
        item = self.items.get(iid)
        if item is None or item.get("title"):
            return
        item.pop("marks", None)
        item.pop("marks_key", None)
        if not item["opts"].remove_ads:
            self.show_marks(iid, "")
            return
        if item["opts"].marks is not None:
            self.refresh_marks(iid)
            return
        try:
            st = Path(item["src"]).stat()
        except OSError:
            return
        key = (str(item["src"]), st.st_size, int(st.st_mtime), item["opts"].pattern)
        item["marks_key"] = key
        if key in self.marks_cache:
            self.marks_arrived(iid, key, self.marks_cache[key])
            return
        self.refresh_marks(iid)
        self.marks_jobs.put((iid, key))

    def marks_worker(self):
        """Background thread: checks one file at a time and hands the result to the window."""
        while True:
            iid, key = self.marks_jobs.get()
            path, _size, _mtime, pattern = key
            try:
                rx = re.compile(pattern, re.I)
                chapters, duration = video_cleanup.get_chapters(path)
                result = video_cleanup.check_marks(path, chapters,
                                                   lambda t: bool(rx.search(t)), duration)
            except video_cleanup.Cancelled:
                result = None                  # Stop now was pressed: leave the row unchecked
            except (video_cleanup.ProcessingError, re.error, OSError, ValueError, KeyError):
                result = "error"
            self.marks_results.put((iid, key, result))
            try:                                  # ads remembered from other files, if any
                entries = video_cleanup.load_ads()
                if entries and result not in (None, "error"):
                    chapters, _ = video_cleanup.get_chapters(path)
                    spans = video_cleanup.ad_spans(chapters, lambda t: bool(rx.search(t)))
                    self.known_events.put((iid, key, video_cleanup.find_known(path, entries),
                                           spans))
            except (video_cleanup.Cancelled, video_cleanup.ProcessingError, OSError,
                    ValueError, KeyError, re.error):
                pass

    def known_arrived(self, iid, key, known, spans):
        item = self.items.get(iid)
        if item is None or not self.tree.exists(iid) or item.get("marks_key") != key:
            return
        item["known"], item["ad_spans"] = known, spans
        self.refresh_marks(iid)

    def unmarked_known(self, item):
        """The remembered ads in a file that its ad marks don't cover (all of them when it
        has no marks)."""
        spans = item.get("ad_spans") or []
        return [k for k in item.get("known") or []
                if not any(a - 3 <= k[1] and k[0] <= b + 3 for a, b in spans)]

    def poll_marks(self):
        try:
            while True:
                self.marks_arrived(*self.marks_results.get_nowait())
        except queue.Empty:
            pass
        try:
            while True:
                self.detect_event(*self.detect_events.get_nowait())
        except queue.Empty:
            pass
        try:
            while True:
                self.known_arrived(*self.known_events.get_nowait())
        except queue.Empty:
            pass
        self.root.after(300, self.poll_marks)

    def marks_arrived(self, iid, key, result):
        item = self.items.get(iid)
        if item is None or not self.tree.exists(iid) or item.get("marks_key") != key:
            return                             # the row was removed, or its options changed
        if result is None:
            self.show_marks(iid, "")
            return
        if result != "error":
            self.marks_cache[key] = result
        item["marks"] = result
        dlg = self.job_dialog
        if dlg is not None and dlg.win.winfo_exists() and dlg.iid == iid and dlg.marks is None:
            self.root.after_idle(dlg.show_marks)           # the open window shows it at once
        self.refresh_marks(iid)
        if (result != "error" and video_cleanup.marks_summary(result)[0] == "none"
                and self.v_detect.get() and item.get("detected") is None
                and item["opts"].marks is None):
            self.queue_detect(iid)             # the batch option: look for ads unprompted

    def marks_text(self, item):
        """(text, amber?) for the Ad marks column of a file row."""
        opts = item["opts"]
        if not opts.remove_ads:
            return "", False
        if opts.marks is not None:
            n = len(opts.marks)
            return (f"{n} break{'s' if n != 1 else ''}, yours" if n else "no breaks, yours"), False
        d = item.get("detect")
        if d:
            return {"queued": "waiting to look for ads", "stopping": "stopping…"}.get(
                d["state"], f"looking for ads… {int(d['frac'] * 100)}%"), False
        if item.get("detected") is not None:
            n = len(item["detected"])
            return (f"{n} break{'s' if n != 1 else ''} found: review" if n
                    else "no ads found"), n > 0
        result = item.get("marks")
        if result is None:
            return "checking…", False
        if result == "error":
            return "can't check", False
        level, text = video_cleanup.marks_summary(result)
        extra = [k for k in self.unmarked_known(item) if k[1] - k[0] >= video_cleanup.MIN_KNOWN]
        if extra:
            n = len(extra)
            if level == "none":
                return f"{n} known ad{'s' if n != 1 else ''}: review", True
            return f"{text}; {n} known ad{'s' if n != 1 else ''} not marked", True
        return text, level == "check"

    def refresh_marks(self, iid):
        item = self.items.get(iid)
        if item is None or not self.tree.exists(iid):
            return
        text, warn = self.marks_text(item)
        self.show_marks(iid, text, warn)
        dlg = self.job_dialog
        if dlg is not None and dlg.win.winfo_exists() and dlg.iid == iid:
            dlg.show_marks()

    # -- looking through a whole file for ad breaks (asked for, or the batch option)

    def queue_detect(self, iid):
        item = self.items.get(iid)
        if item is None or item.get("title") or item.get("detect"):
            return
        stop = threading.Event()
        item["detect"] = {"state": "queued", "frac": 0.0, "stop": stop}
        item.pop("detect_error", None)
        self.refresh_marks(iid)
        self.detect_jobs.put((iid, stop, str(item["src"])))

    def stop_detect(self, iid):
        d = self.items.get(iid, {}).get("detect")
        if d:
            d["stop"].set()
            d["state"] = "stopping"
            self.refresh_marks(iid)

    def detect_worker(self):
        """Background thread: one whole-file scan at a time (a film takes minutes)."""
        while True:
            iid, stop, path = self.detect_jobs.get()
            if stop.is_set():
                self.detect_events.put((iid, stop, "stopped", None))
                continue
            self.detect_events.put((iid, stop, "running", None))
            try:
                duration = video_cleanup.get_chapters(path)[1]
                breaks = video_cleanup.detect_breaks(
                    path, duration, stop=stop,
                    progress=lambda f, iid=iid, stop=stop: self.detect_events.put(
                        (iid, stop, "progress", f)))
            except video_cleanup.Cancelled:
                self.detect_events.put((iid, stop, "stopped", None))
            except (video_cleanup.ProcessingError, OSError, ValueError, KeyError) as e:
                self.detect_events.put((iid, stop, "error", str(e)))
            else:
                self.detect_events.put((iid, stop, "done", breaks))

    def detect_event(self, iid, stop, kind, value):
        item = self.items.get(iid)
        d = item.get("detect") if item else None
        if d is None or d["stop"] is not stop or not self.tree.exists(iid):
            return                             # the row went away, or this is an old search
        name = self.tree.set(iid, "file")
        if kind == "running":
            d["state"] = "running"
        elif kind == "progress":
            if int(value * 100) != int(d["frac"] * 100):
                d["frac"] = value
            else:
                return
        else:
            item.pop("detect")
            if kind == "done":
                item["detected"] = value
                self.log_line(f"{name}: {len(value)} likely ad break(s) found; click the row and "
                              "Review ad breaks to check them" if value else
                              f"{name}: no likely ad breaks found")
                self.save_batch()
            elif kind == "error":
                item["detect_error"] = value
                self.log_line(f"{name}: could not look for ads: {value[-200:]}")
        self.refresh_marks(iid)

    def show_marks(self, iid, text, warn=False):
        self.tree.set(iid, "marks", text)
        if self.is_pending(iid):
            self.tree.item(iid, tags=("warn",) if warn else ())

    def marks_report(self, iid):
        """(text, warn) about the marks of a row, for its job window."""
        item = self.items.get(iid)
        if item is None or item.get("title"):
            return "", False
        result = item.get("marks")
        if item["opts"].marks is not None and item["opts"].remove_ads:
            return "Ad breaks chosen by you.", False
        d = item.get("detect")
        if d:
            return ("Looking through the whole file for ad breaks: "
                    f"{self.marks_text(item)[0]}. This takes several minutes."), False
        if item.get("detect_error"):
            return "Looking for ads failed: " + item["detect_error"][-200:], True
        if item.get("detected") is not None:
            n = len(item["detected"])
            return ((f"{n} likely ad break{'s' if n != 1 else ''} found by looking through the "
                     "file. Press Review ad breaks to check each one before anything is cut.")
                    if n else "No likely ad breaks were found by looking through the file."), n > 0
        extra = [k for k in self.unmarked_known(item) if k[1] - k[0] >= video_cleanup.MIN_KNOWN]
        if result is not None and result != "error" and extra:
            level, text = video_cleanup.marks_summary(result)
            lines = [text[0].upper() + text[1:] + "." if level != "none" else
                     "The file has no ad marks."]
            lines.append("The sound of ads remembered from other files is here"
                         + (", not covered by a mark" if level != "none" else "") + ":")
            lines += [f"  {video_cleanup.format_time(a)} - {video_cleanup.format_time(b)}"
                      for a, b in extra[:6]]
            lines.append("Press Review ad breaks to see them.")
            return "\n".join(lines), True
        if result is None:
            return ("Not checked." if not item["opts"].remove_ads else
                    "Still checking the marks against the picture and sound…"), False
        if result == "error":
            return "The marks could not be checked.", False
        level, text = video_cleanup.marks_summary(result)
        lines = [text[0].upper() + text[1:] + "."]
        if level == "unverified":
            lines.append("There is no black, silent gap near any mark, as when ads are joined "
                         "without one, so the picture can't confirm them.")
        lines += [video_cleanup.describe_mark(m) for m in result if m["state"] != "ok"]
        return "\n".join(lines), level == "check"

    def probe_hardware(self):
        """Try the graphics card's encoder (about a second) without holding up the window."""
        self.hw_probe = queue.Queue()
        self.marks_cache = {}                  # (path, size, mtime, pattern) -> check result
        self.marks_jobs, self.marks_results = queue.Queue(), queue.Queue()
        threading.Thread(target=self.marks_worker, daemon=True).start()
        self.known_events = queue.Queue()
        self.detect_jobs, self.detect_events = queue.Queue(), queue.Queue()
        threading.Thread(target=self.detect_worker, daemon=True).start()
        self.root.after(300, self.poll_marks)
        threading.Thread(target=lambda: self.hw_probe.put(
            bool(video_cleanup.hardware_encoders())), daemon=True).start()
        self.root.after(200, self.poll_hardware)

    def poll_hardware(self):
        try:
            found = self.hw_probe.get_nowait()
        except queue.Empty:
            self.root.after(200, self.poll_hardware)
            return
        self.hardware_found(found)

    def hardware_found(self, found):
        self.caps["hardware"] = found
        if not found:
            self.panel.apply_capabilities(**self.caps)
            if self.job_dialog is not None and self.job_dialog.win.winfo_exists():
                self.job_dialog.panel.apply_capabilities(**self.caps)

    # ------------------------------------------------------------ settings / log

    def save_settings(self):
        self.settings["output_dir"] = self.v_output.get().strip()
        self.settings["skip_start"] = self.panel.v_start.get().strip() or DEFAULTS["skip_start"]
        self.settings["skip_end"] = self.panel.v_end.get().strip() or DEFAULTS["skip_end"]
        self.settings["quality"] = self.panel.v_quality.get().strip() or DEFAULTS["quality"]
        self.settings["chime"] = bool(self.v_chime.get())
        self.settings["detect_unmarked"] = bool(self.v_detect.get())
        self.settings["remember_ads"] = bool(self.v_remember.get())
        self.settings["quit_after"] = bool(self.v_quit_after.get())
        self.settings["codec"] = self.panel.v_codec.get()
        self.settings["preset"] = self.panel.v_preset.get()
        self.settings["hardware"] = bool(self.panel.v_hw.get())
        self.settings["format"] = self.panel.format_key()
        self.settings["max_height"] = self.panel.v_maxh.get().strip() or DEFAULTS["max_height"]
        for side in SIDES:
            self.settings[f"crop_{side}"] = self.panel.v_crop[side].get().strip() or "0"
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
        """Options snapshot from the main panel, or None (after telling the user) if invalid."""
        return self.panel.options()

    @staticmethod
    def describe(opts, recursive):
        parts = ["keyframe cuts" if not opts.exact else "exact cuts"]
        if not opts.remove_ads:
            parts.insert(0, "keep ads")
        if opts.skip_start:
            parts.append(f"skip start {opts.skip_start:g}s")
        if opts.skip_end:
            parts.append(f"skip end {opts.skip_end:g}s")
        if opts.reencode and not (opts.crop_active or opts.auto_crop):
            parts.append("re-encode all")
        if opts.codec == "h265":
            parts.append("H.265")
        if opts.hardware != "off" and (opts.reencode or opts.crop_active or opts.auto_crop
                                       or opts.max_height or opts.codec == "h265"):
            parts.append("graphics card")
        if opts.format != "mp4":
            parts.append("MKV" if opts.format == "mkv" else "format like source")
        if opts.preset:
            parts.append(f"preset {opts.preset}")
        if opts.max_height:
            parts.append(f"max height {opts.max_height}")
        if opts.auto_crop:
            parts.append("auto crop")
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

    # ------------------------------------------------------------ saved batch

    def save_batch(self):
        """Write the items that are not finished (waiting, cancelled, failed, or running
        when the program stopped) so they come back next time. Finished ones are not kept."""
        entries = []
        for iid, item in self.items.items():
            status = self.tree.set(iid, "status")
            if status.startswith(("Done", "Skipped")):
                continue
            entries.append({"src": str(item["src"]), "rel": str(item["rel"]),
                            "title": item.get("title"), "duration": item.get("duration"),
                            "name": self.tree.set(iid, "file"),
                            "opts": asdict(item["opts"]), "detected": item.get("detected"),
                            "desc": self.tree.set(iid, "options"),
                            "status": status if status.startswith("Failed") else "Queued"})
        try:
            if not entries:
                BATCH_FILE.unlink(missing_ok=True)
                return
            BATCH_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = BATCH_FILE.with_name(BATCH_FILE.name + ".tmp")
            tmp.write_text(json.dumps({"version": 1, "items": entries}, indent=1),
                           encoding="utf-8")
            os.replace(tmp, BATCH_FILE)            # never leave a half-written list
        except OSError:
            pass

    def restore_batch(self):
        try:
            data = json.loads(BATCH_FILE.read_text(encoding="utf-8"))
            entries = data["items"]
        except (OSError, ValueError, KeyError, TypeError):
            return
        known = {f.name for f in fields(video_cleanup.Options)}
        restored = missing = 0
        for e in entries:
            try:
                src = Path(e["src"])
                title = e.get("title")
                if not (video_cleanup.is_dvd_source(src) if title else src.is_file()):
                    missing += 1
                    continue
                opts = video_cleanup.Options(**{k: v for k, v in e["opts"].items() if k in known})
                failed = str(e.get("status", "")).startswith("Failed")
                iid = self.tree.insert("", "end", values=(
                    str(e.get("name") or src.name), str(e.get("desc", "")),
                    e["status"] if failed else "Queued"), tags=("failed",) if failed else ())
                self.items[iid] = {"src": src, "rel": Path(e.get("rel", ".")), "opts": opts,
                                   "title": title}
                if e.get("duration"):
                    self.items[iid]["duration"] = float(e["duration"])
                if isinstance(e.get("detected"), list):
                    self.items[iid]["detected"] = e["detected"]
                if not failed:
                    self.queue_marks(iid)
                restored += 1
            except (KeyError, TypeError, ValueError):
                missing += 1
        if restored or missing:
            self.log_line(f"Restored {restored} unfinished file(s) from last time"
                          + (f"; {missing} no longer exist or could not be read" if missing
                             else ""))
        self.update_summary()
        self.save_batch()

    def add_paths(self, paths):
        opts = self.current_options()
        if opts is None:
            return
        recursive = self.panel.v_recursive.get()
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
            self.queue_marks(iid)
            added += 1
        self.log_line(f"Added {added} file(s)" + (f" ({len(found) - added} already queued)"
                                                  if added < len(found) else ""))
        self.update_summary()
        self.save_batch()

    # ------------------------------------------------------------ drag and drop

    def enable_drop(self):
        """Accept files dropped anywhere on the window (the list lights up while one is
        over it)."""
        call, register = self.root.tk.call, self.root.register
        on_drop = register(self.on_drop)
        on_enter = register(lambda: self.drop_hover(True) or "copy")
        on_leave = register(lambda: self.drop_hover(False) or "copy")

        def widgets(w):
            yield w
            for child in w.winfo_children():
                if not isinstance(child, tk.Toplevel):
                    yield from widgets(child)
        for w in widgets(self.root):
            call("tkdnd::drop_target", "register", str(w), "DND_Files")
            call("bind", str(w), "<<Drop:DND_Files>>", f"{on_drop} %D")
            call("bind", str(w), "<<DropEnter>>", on_enter)
            call("bind", str(w), "<<DropLeave>>", on_leave)

    def drop_hover(self, over):
        self.list_frame.configure(highlightbackground=PRIMARY if over else BORDER,
                                  highlightthickness=2 if over else 1)

    def on_drop(self, data):
        """Called by the drop extension: answer at once, and do the work afterwards (a
        dialog opened here would hold up the program the files came from)."""
        self.drop_hover(False)
        self.root.after(10, self.files_dropped, data)
        return "copy"

    def files_dropped(self, data):
        """Handle dropped paths (a Tcl list): video files and folders join the batch, a disc
        image or VIDEO_TS folder is opened as a DVD, anything else is named in the log."""
        paths = [Path(p) for p in self.root.tk.splitlist(data)]
        if self.running:
            self.log_line("note: files can be added when the batch has finished")
            return
        discs = [p for p in paths if video_cleanup.is_dvd_source(p)]
        rest = [p for p in paths if p not in discs]
        media = [p for p in rest if p.is_dir() or p.suffix.lower() in video_cleanup.VIDEO_EXTS]
        for p in rest:
            if p not in media:
                self.log_line(f"note: {p.name} is not a video file, ignored")
        if media:
            self.add_paths(media)
        if discs:
            if len(discs) > 1:
                self.log_line(f"note: only one disc can be read at a time; reading "
                              f"{discs[0].name}, drop the others afterwards")
            self.scan_dvd(str(discs[0]))

    # ------------------------------------------------------------ DVD

    def add_dvd(self):
        menu = tk.Menu(self.root, tearoff=0, bg="white", fg=TEXT, activebackground=SELECT,
                       activeforeground="white", relief=tk.FLAT, font=(self.ui, 10))
        for dev, model, has_disc in video_cleanup.optical_drives():
            menu.add_command(
                label=f"Drive {dev} ({model}{'' if has_disc else ', no disc'})",
                state="normal" if has_disc else "disabled",
                command=lambda d=dev: self.scan_dvd(d))
        if menu.index("end") is not None:
            menu.add_separator()
        menu.add_command(label="Disc image (.iso)…", command=lambda: self.scan_dvd(
            filedialog.askopenfilename(title="Choose a DVD image", initialdir=self.initial_dir(),
                                       filetypes=[("DVD images", "*.iso"), ("All files", "*.*")])))
        menu.add_command(label="Folder containing VIDEO_TS…", command=lambda: self.scan_dvd(
            filedialog.askdirectory(title="Choose the DVD folder (the one holding VIDEO_TS)",
                                    mustexist=True, initialdir=self.initial_dir())))
        menu.tk_popup(self.btn_dvd.winfo_rootx(),
                      self.btn_dvd.winfo_rooty() + self.btn_dvd.winfo_height())

    def scan_dvd(self, name):
        if not name:
            return
        src = Path(name)
        if not video_cleanup.is_dvd_source(src):
            messagebox.showerror("Not a DVD", "That is not a DVD image or a folder holding "
                                 "VIDEO_TS.", parent=self.root)
            return
        if src.is_file() or src.is_dir():              # not for a drive
            self.settings["input_dir"] = str(src.parent)
            self.save_settings()
        self.btn_dvd.configure(state="disabled")
        self.set_summary("Reading the disc…")

        def scan():
            try:
                self.q.put(("dvdscan", src, video_cleanup.dvd_scan(src)))
            except Exception as e:                      # shown by the UI thread
                self.q.put(("dvdscan", src, e))
        threading.Thread(target=scan, daemon=True).start()

    def dvd_scanned(self, src, result):
        self.btn_dvd.configure(state="disabled" if self.running else "normal")
        self.update_summary()
        if isinstance(result, Exception):
            messagebox.showerror("Can't read the DVD", str(result), parent=self.root)
        elif not any("error" not in t for t in result):
            messagebox.showerror("Can't read the DVD", "No title on the disc could be read.",
                                 parent=self.root)
        else:
            DvdPicker(self, src, result)

    def add_dvd_titles(self, src, titles, audio_track, deinterlace):
        opts = self.current_options()
        if opts is None:
            return False
        opts = replace(opts, dvd_audio=audio_track, deinterlace=deinterlace)
        queued = {(it["src"], it.get("title")) for iid, it in self.items.items()
                  if self.tree.set(iid, "status") in PENDING}
        name = video_cleanup.dvd_name(src)
        added = 0
        for t in titles:
            if (src, t["title"]) in queued:
                continue
            iid = self.tree.insert("", "end", values=(
                f"{name} – title {t['title']} ({video_cleanup.format_duration(t['duration'])})",
                self.describe_dvd(opts), "Queued"))
            self.items[iid] = {"src": src, "rel": Path("."), "opts": replace(opts),
                               "title": t["title"], "duration": t["duration"]}
            added += 1
        self.log_line(f"Added {added} DVD title(s)" + (f" ({len(titles) - added} already "
                                                       "queued)" if added < len(titles) else ""))
        self.update_summary()
        self.save_batch()
        return True

    @staticmethod
    def describe_dvd(opts):
        parts = ["DVD", "H.265" if opts.codec == "h265" else "H.264"]
        if opts.hardware != "off":
            parts.append("graphics card")
        if opts.format != "mp4":
            parts.append("MKV" if opts.format == "mkv" else "MKV if subtitles")
        if opts.subtitles:
            parts.append("subtitles")
        if opts.preset:
            parts.append(f"preset {opts.preset}")
        if opts.quality is not None:
            parts.append(f"CRF {opts.quality}")
        if opts.max_height:
            parts.append(f"max height {opts.max_height}")
        if opts.auto_crop:
            parts.append("auto crop")
        elif opts.crop_active:
            parts.append(f"crop L{opts.crop_left} R{opts.crop_right} "
                         f"T{opts.crop_top} B{opts.crop_bottom}")
        if opts.deinterlace != "auto":
            parts.append(f"deint. {opts.deinterlace}")
        parts.append(f"audio {opts.dvd_audio}" if opts.dvd_audio else "all audio")
        return ", ".join(parts)

    def open_preview(self):
        """Crop preview: a frame of a video with the crop outlined; fills in the crop fields."""
        files = {i: it for i, it in self.items.items() if not it.get("title")}
        sel = [i for i in self.tree.selection() if i in files]
        item = files[sel[0]] if sel else next(iter(files.values()), None)
        if item:
            src = item["src"]
        else:
            chosen = filedialog.askopenfilename(parent=self.root, title="Choose a video to preview",
                                                initialdir=self.initial_dir(), filetypes=FILETYPES)
            if not chosen:
                return
            src = Path(chosen)
        try:
            CropPreview(self, src)
        except video_cleanup.ProcessingError as e:
            messagebox.showerror("Preview failed", str(e), parent=self.root)

    NAME_MARK = "; name: "

    def row_clicked(self, event):
        """A click on a waiting row opens its options (Shift or Ctrl-click only selects)."""
        if event.state & 0x5:
            return
        iid = self.tree.identify_row(event.y)
        if not iid or iid not in self.items or not self.is_pending(iid):
            return
        if self.job_dialog is not None and self.job_dialog.win.winfo_exists():
            self.job_dialog.win.destroy()
        self.job_dialog = JobDialog(self, iid)

    def set_job_options(self, iid, opts):
        """Store new options for a waiting item and show them in its row."""
        item = self.items[iid]
        recheck = (opts.remove_ads, opts.pattern, opts.marks) != (
            item["opts"].remove_ads, item["opts"].pattern, item["opts"].marks)
        item["opts"] = opts
        old = self.tree.set(iid, "options")
        text = self.describe_dvd(opts) if item.get("title") else \
            self.describe(opts, ", subfolders" in old)
        if opts.output_name:
            ext = video_cleanup.output_format(opts.format, item["src"], disc=bool(item.get("title")),
                                              subtitles=opts.subtitles)
            text += f"{self.NAME_MARK}{opts.output_name}.{ext}"
        self.tree.set(iid, "options", text)
        if recheck:
            self.queue_marks(iid)
        self.save_batch()

    def on_select(self, _event=None):
        sel = self.tree.selection()
        if len(sel) == 1 and sel[0] in self.items:
            self.v_path.set(str(self.items[sel[0]]["src"]))
        else:
            self.v_path.set(f"{len(sel)} selected" if sel else
                            "Click a waiting row to change its options or its output name."
                            if self.items else "")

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
            self.stop_detect(iid)
            self.tree.delete(iid)
            self.items.pop(iid, None)
        self.update_summary()
        self.save_batch()

    def clear_all(self):
        for iid in list(self.items):
            self.stop_detect(iid)
            self.tree.delete(iid)
        self.items.clear()
        self.update_summary()
        self.save_batch()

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
        for b in (self.btn_files, self.btn_folder, self.btn_dvd, self.btn_remove, self.btn_clear,
                  self.btn_start, self.btn_browse, self.btn_beside):
            b.configure(state=idle)
        self.btn_stop.configure(state="normal" if running else "disabled")
        self.btn_cancel.configure(state="normal" if running else "disabled")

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
            self.tree.item(iid, tags=("warn",) if self.tree.set(iid, "marks").startswith("check")
                           else ())
            self.tree.set(iid, "status", "Queued")
        self.remember_now = bool(self.v_remember.get())
        self.counts = {"done": 0, "skipped": 0, "failed": 0}
        self.batch_size = len(todo)
        self.progress.configure(maximum=len(todo), value=0)
        self.stop_event.clear()
        self.cancel_event.clear()
        self.weights = {iid: self.weight(self.items[iid]) for iid in todo}
        self.total_w, self.done_w, self.cur_frac = sum(self.weights.values()) or 1, 0, None
        self.t0 = time.monotonic()
        self.set_running(True)
        batch = [(iid, self.items[iid]) for iid in todo]
        threading.Thread(target=self.worker, args=(batch, outroot), daemon=True).start()
        self.set_summary(self.working_text())

    @staticmethod
    def weight(item):
        """How much work an item is, for the time estimate: roughly the size of the video."""
        if item.get("title"):
            return item.get("duration", 1800) * 400_000
        try:
            return max(item["src"].stat().st_size, 1)
        except OSError:
            return 1

    @staticmethod
    def time_left(seconds):
        if seconds < 60:
            return "less than a minute"
        minutes = round(seconds / 60)
        return f"about {minutes} min" if minutes < 60 else \
            f"about {minutes // 60} h {minutes % 60:02d} min"

    def working_text(self):
        """"Working… 2 of 5", with a time estimate once enough is done to make one."""
        text = f"Working… {sum(self.counts.values())} of {self.batch_size}"
        done = self.done_w
        if self.cur_frac:
            iid, fraction = self.cur_frac
            done += self.weights.get(iid, 0) * fraction
        elapsed = time.monotonic() - self.t0
        if elapsed >= 20 and done / self.total_w >= 0.03:
            text += f" — {self.time_left(elapsed * (self.total_w - done) / done)} left"
        return text

    def stop(self):
        self.stop_event.set()
        self.btn_stop.configure(state="disabled")
        self.set_summary("Stopping after the current file…")

    def cancel_now(self):
        if not self.running:
            return
        if not messagebox.askyesno("Stop now",
                                   "Stop right away? The file being made is discarded, and "
                                   "the files still waiting stay in the list."):
            return
        self.stop_event.set()
        self.cancel_event.set()
        self.btn_stop.configure(state="disabled")
        self.btn_cancel.configure(state="disabled")
        self.set_summary("Stopping…")

    def worker(self, batch, outroot):
        """Runs in a background thread; talks to the UI only through the queue."""
        video_cleanup.set_cancel(self.cancel_event)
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
                    self.q.put(("frac", iid, fraction))

            try:
                log = lambda m: self.q.put(("log", m))
                if item.get("title"):
                    outdir = outroot or video_cleanup.dvd_outdir(item["src"])
                    kind, detail = video_cleanup.process_dvd(
                        item["src"], item["title"], outdir, item["opts"], log=log,
                        progress=report)
                else:
                    kind, detail = video_cleanup.process(item["src"], outdir, item["opts"],
                                                         log=log, progress=report)
                if kind == "planned":
                    self.q.put(("status", iid, "Skipped: dry run", "skipped"))
                elif kind == "done":
                    self.q.put(("status", iid, f"Done → {detail.name}", "done"))
                    if self.remember_now and not item.get("title"):
                        self.remember_ads(item, log)
                else:
                    self.q.put(("status", iid, f"Skipped: {detail}", "skipped"))
            except video_cleanup.Cancelled:
                self.q.put(("log", f"{item['src'].name}: stopped; nothing was kept"))
                self.q.put(("status", iid, "Cancelled", None))
            except Exception as e:                       # report, keep going with the batch
                self.q.put(("log", f"{item['src'].name}: failed: {e}"))
                self.q.put(("status", iid, f"Failed: {str(e).splitlines()[0][:120]}", "failed"))
        video_cleanup.set_cancel(None)
        self.q.put(("finished",))

    @staticmethod
    def remember_ads(item, log):
        """After a file was cut: keep the sound of the ads that are certain (the person's own
        breaks, or marks the picture confirmed) so they can be recognised in other files."""
        try:
            spans = video_cleanup.trusted_ads(item["src"], item["opts"])
            if spans:
                added, again = video_cleanup.learn_ads(item["src"], spans)
                log(f"{item['src'].name}: remembered {added} new ad stretch"
                    f"{'es' if added != 1 else ''}" + (f", {again} seen before" if again else ""))
        except (video_cleanup.Cancelled, video_cleanup.ProcessingError, OSError, ValueError):
            pass                                     # remembering is a bonus, never an error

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
                        self.save_batch()                # a finished file is not kept
                        self.done_w += self.weights.get(iid, 0)
                        self.cur_frac = None
                        self.progress.configure(value=sum(self.counts.values()))
                        self.set_summary(self.working_text())
                elif msg[0] == "frac":
                    self.cur_frac = (msg[1], msg[2])
                    if not self.stop_event.is_set():
                        self.set_summary(self.working_text())
                elif msg[0] == "dvdscan":
                    self.dvd_scanned(msg[1], msg[2])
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
        self.save_batch()
        if self.quit_when_done:                  # the user chose to quit while it ran
            self.root.destroy()
            return
        if self.stop_event.is_set():             # stopped by hand: they are here
            return
        chimed = self.v_chime.get() and play_chime(self.root) is not None
        if self.v_quit_after.get() and not c["failed"]:
            self.save_settings()
            # leave time for the chime to be heard before the window goes away
            self.root.after(2200 if chimed else 0, self.root.destroy)

    def on_close(self):
        for iid in list(self.items):
            self.stop_detect(iid)
        self.save_settings()
        self.save_batch()
        if self.running:
            if not messagebox.askyesno("Batch running",
                                       "A batch is running. Stop after the current file and quit?"):
                return
            self.quit_when_done = True
            self.stop()
            return
        self.root.destroy()


class DvdPicker:
    """Lists the titles found on a disc; the chosen ones are added to the batch."""

    def __init__(self, app, src, titles):
        self.app, self.src = app, Path(src)
        self.titles = {str(t["title"]): t for t in titles if "error" not in t}
        bad = len(titles) - len(self.titles)
        ui = app.ui
        self.win = win = tk.Toplevel(app.root)
        win.title("DVD titles")
        win.configure(bg="white")
        win.transient(app.root)
        win.geometry("780x540")
        body = tk.Frame(win, bg="white")
        body.pack(fill=tk.BOTH, expand=True, padx=15, pady=12)
        tk.Label(body, text=video_cleanup.dvd_name(src), font=(ui, 14), fg=PRIMARY, bg="white",
                 anchor="w").pack(fill=tk.X)
        tk.Label(body, text="Choose the titles to convert (the longest is chosen for you; "
                 "titles under two minutes are usually menus).", font=(ui, 10), fg=MUTED,
                 bg="white", anchor="w").pack(fill=tk.X, pady=(0, 6))
        wrap = tk.Frame(body, bg="white", highlightthickness=1, highlightbackground=BORDER)
        wrap.pack(fill=tk.BOTH, expand=True)
        cols = (("title", "Title", 50), ("length", "Length", 80), ("chapters", "Chapters", 90),
                ("picture", "Picture", 80), ("audio", "Audio", 380))
        self.tree = ttk.Treeview(wrap, columns=[c[0] for c in cols], show="headings",
                                 selectmode="extended", height=7)
        for key, text, width in cols:
            self.tree.heading(key, text=text, anchor="w")
            self.tree.column(key, width=width, anchor="w", stretch=key == "audio")
        self.tree.pack(fill=tk.BOTH, expand=True)
        sb = ThinScrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        for key, t in self.titles.items():
            v = t["video"]
            audio = ", ".join(f"{c} {ch}ch {lang}" for c, ch, lang in t["audio"]) or "none"
            self.tree.insert("", "end", iid=key, values=(
                t["title"], video_cleanup.format_duration(t["duration"]), len(t["chapters"]),
                f"{v['width']}x{v['height']}", audio))
        longest = max(self.titles.values(), key=lambda t: t["duration"])
        self.tree.selection_set(str(longest["title"]))
        self.tree.see(str(longest["title"]))
        if bad:
            tk.Label(body, text=f"{bad} title(s) could not be read (a truncated or damaged "
                     "disc image does this) and are not listed.", font=(ui, 10), fg=AMBER,
                     bg="white", anchor="w").pack(fill=tk.X, pady=(4, 0))

        row = tk.Frame(body, bg="white")
        row.pack(fill=tk.X, pady=(10, 0))
        tk.Label(row, text="Audio", font=(ui, 11), fg=TEXT, bg="white").pack(side=tk.LEFT)
        most = max(len(t["audio"]) for t in self.titles.values())
        self.v_audio = tk.StringVar(value="All tracks")
        ttk.Combobox(row, textvariable=self.v_audio, state="readonly", width=11, font=(ui, 11),
                     values=["All tracks"] + [f"Track {k}" for k in range(1, most + 1)]
                     ).pack(side=tk.LEFT, padx=(6, 16))
        tk.Label(row, text="Deinterlace", font=(ui, 11), fg=TEXT, bg="white").pack(side=tk.LEFT)
        self.v_deint = tk.StringVar(value="Auto")
        ttk.Combobox(row, textvariable=self.v_deint, state="readonly", width=8, font=(ui, 11),
                     values=("Auto", "Always", "Off")).pack(side=tk.LEFT, padx=(6, 0))
        tk.Label(body, text="Auto deinterlaces only the pictures the disc marks as interlaced. "
                 "The crop, size, codec and quality options in the main window apply.",
                 font=(ui, 9), fg=MUTED, bg="white", anchor="w", wraplength=700,
                 justify="left").pack(fill=tk.X, pady=(4, 0))

        btns = tk.Frame(body, bg="white")
        btns.pack(fill=tk.X, pady=(12, 0))
        app.button(btns, "Add to batch", self.add).pack(side=tk.LEFT)
        app.button(btns, "Cancel", self.win.destroy, primary=False).pack(side=tk.LEFT, padx=10)
        win.grab_set()
        DvdPicker.last = self

    def add(self):
        chosen = [self.titles[i] for i in self.tree.selection()]
        if not chosen:
            messagebox.showinfo("Choose titles", "Select at least one title.", parent=self.win)
            return
        audio = 0 if self.v_audio.get() == "All tracks" else int(self.v_audio.get().split()[-1])
        if self.app.add_dvd_titles(self.src, chosen, audio, self.v_deint.get().lower()):
            self.win.destroy()


class ReviewDialog:
    """Review and edit where a file's ad breaks are. The breaks start as the file's own ad
    chapters (or the ones edited earlier); each can be moved, removed or added, with the
    frames either side of every edge shown so a cut can be checked by eye. "Use these
    breaks" hands the list back as the job's ad spans."""

    TL_H = 44
    THUMB_W, STEP_W = 190, 320

    def __init__(self, app, src, breaks, pattern, on_done, parent, hint=""):
        self.app, self.src, self.on_done = app, Path(src), on_done
        self.pattern = pattern
        self.duration = video_cleanup.get_chapters(self.src)[1]
        self.breaks = [list(b) for b in breaks]
        self.tl_w = 820                         # follows the window's width
        self.pos = 0.0
        self.sel = None                         # the break being edited (one of self.breaks)
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.images = {}
        self.jobs = queue.Queue()
        ui = app.ui
        self.win = win = tk.Toplevel(app.root)
        win.title("Review ad breaks")
        win.configure(bg="white")
        win.transient(parent)
        win.protocol("WM_DELETE_WINDOW", self.close)
        main = tk.Frame(win, bg="white")
        main.pack(fill=tk.BOTH, expand=True, padx=15, pady=(10, 12))
        head = tk.Frame(main, bg="white")
        head.pack(fill=tk.X, pady=(0, 6))
        title = self.src.name
        tk.Label(head, text=title if len(title) < 60 else title[:57] + "…", font=(ui, 14),
                 fg=PRIMARY, bg="white").pack(side=tk.LEFT)
        app.button(head, "Cancel", self.close, primary=False).pack(side=tk.RIGHT)
        foot = tk.Frame(main, bg="white")
        foot.pack(side=tk.BOTTOM, fill=tk.X, pady=(10, 0))
        app.button(foot, "Use these breaks", self.commit).pack(side=tk.RIGHT)
        self.note = tk.Label(foot, text="", font=(ui, 10), fg=MUTED, bg="white", anchor="w")
        self.note.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # -- timeline: click or drag to look at another place in the file
        self.canvas = tk.Canvas(main, width=self.tl_w, height=self.TL_H, bg="white",
                                highlightthickness=1, highlightbackground=BORDER)
        self.canvas.pack(fill=tk.X)
        self.canvas.bind("<Configure>", self.on_resize)
        self.canvas.bind("<Button-1>", self.on_timeline)
        self.canvas.bind("<B1-Motion>", self.on_timeline)
        self.canvas.bind("<ButtonRelease-1>", lambda e: self.load_browse())

        mid = tk.Frame(main, bg="white")
        mid.pack(fill=tk.X, pady=(8, 0))
        # -- left: the frame at the position, and buttons to set a break from it
        left = tk.Frame(mid, bg="white")
        left.pack(side=tk.LEFT, anchor="n")
        self.browse = tk.Label(left, bg="#222222", width=self.STEP_W // 8, height=11)
        self.browse.pack()
        self.pos_label = tk.Label(left, text="", font=(ui, 10), fg=MUTED, bg="white")
        self.pos_label.pack(anchor="w", pady=(3, 0))
        step = tk.Frame(left, bg="white")
        step.pack(anchor="w", pady=(2, 0))
        for text, d in (("−10 s", -10), ("−1 s", -1), ("−0.1", -0.1), ("+0.1", 0.1),
                        ("+1 s", 1), ("+10 s", 10)):
            self.small(step, text, lambda d=d: self.move_pos(d)).pack(side=tk.LEFT, padx=(0, 3))
        here = tk.Frame(left, bg="white")
        here.pack(anchor="w", pady=(6, 0))
        app.button(here, "New break from here", self.new_break, primary=False).pack(
            side=tk.LEFT, padx=(0, 6))
        app.button(here, "Starts here", lambda: self.set_edge(0, self.pos),
                   primary=False).pack(side=tk.LEFT, padx=(0, 6))
        app.button(here, "Ends here", lambda: self.set_edge(1, self.pos),
                   primary=False).pack(side=tk.LEFT)

        # -- right: the list of breaks
        right = tk.Frame(mid, bg="white")
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(14, 0))
        box = tk.Frame(right, bg="white", highlightthickness=1, highlightbackground=BORDER)
        box.pack(fill=tk.BOTH, expand=True)
        self.tree = ttk.Treeview(box, columns=("start", "end", "length"), show="headings",
                                 selectmode="browse", height=6)
        for col, text, width in (("start", "Ad starts", 110), ("end", "Ad ends", 110),
                                 ("length", "Length", 80)):
            self.tree.heading(col, text=text, anchor="w")
            self.tree.column(col, width=width, anchor="w")
        self.tree.pack(fill=tk.BOTH, expand=True)
        self.tree.bind("<<TreeviewSelect>>", self.on_pick)
        self.empty = tk.Label(box, text="No ad breaks.\nScrub to where an ad starts\n"
                              "and press New break from here.", font=(ui, 10), fg=MUTED,
                              bg="white")
        buttons = tk.Frame(right, bg="white")
        buttons.pack(fill=tk.X, pady=(6, 0))
        app.button(buttons, "Remove break", self.remove_break, primary=False).pack(side=tk.LEFT)
        app.button(buttons, "Start over", self.start_over, primary=False).pack(
            side=tk.LEFT, padx=(6, 0))

        # -- the selected break: exact times and the frames on both sides of each edge
        outer, edit = app.section(main, "Selected break")
        outer.pack(fill=tk.X, pady=(10, 0))
        self.edge_vars, self.thumbs, self.edge_hint = [], [], []
        grid = tk.Frame(edit, bg="white")
        grid.pack(fill=tk.X, padx=12, pady=8)
        for col, (label, kept_first) in enumerate((("Ad starts", True), ("Ad ends", False))):
            f = tk.Frame(grid, bg="white")
            f.grid(row=0, column=col, sticky="nw", padx=(0, 24))
            row = tk.Frame(f, bg="white")
            row.pack(anchor="w")
            tk.Label(row, text=label, font=(ui, 11), fg=TEXT, bg="white").pack(side=tk.LEFT)
            var = tk.StringVar()
            entry = ttk.Entry(row, textvariable=var, width=11, font=(ui, 11))
            entry.pack(side=tk.LEFT, padx=6)
            entry.bind("<Return>", lambda e, k=col: self.typed(k))
            entry.bind("<FocusOut>", lambda e, k=col: self.typed(k))
            self.edge_vars.append(var)
            for text, d in (("−1", -1), ("−0.1", -0.1), ("+0.1", 0.1), ("+1", 1)):
                self.small(row, text, lambda k=col, d=d: self.nudge(k, d)).pack(
                    side=tk.LEFT, padx=(0, 3))
            self.small(row, "Snap to gap", lambda k=col: self.snap(k)).pack(
                side=tk.LEFT, padx=(6, 0))
            pics = tk.Frame(f, bg="white")
            pics.pack(anchor="w", pady=(6, 0))
            pair = []
            for k, caption in enumerate(("kept" if kept_first else "removed",
                                         "removed" if kept_first else "kept")):
                cell = tk.Frame(pics, bg="white")
                cell.pack(side=tk.LEFT, padx=(0, 8))
                img = tk.Label(cell, bg="#222222", width=self.THUMB_W // 8, height=6)
                img.pack()
                tk.Label(cell, text=f"{'before' if k == 0 else 'after'} the edge: {caption}",
                         font=(ui, 9), fg=MUTED, bg="white").pack(anchor="w")
                pair.append(img)
            self.thumbs.append(pair)
        self.msg = tk.Label(edit, text=hint, font=(ui, 10), fg=AMBER, bg="white", anchor="w")
        self.msg.pack(fill=tk.X, padx=12, pady=(0, 6))

        win.bind("<Escape>", lambda _e: self.close())
        self.refresh_all()
        win.update_idletasks()
        win.minsize(win.winfo_reqwidth(), win.winfo_reqheight())
        self.poll()
        win.grab_set()
        if self.breaks:
            self.select(self.breaks[0])
            self.pos = self.breaks[0][0]
        self.draw()
        self.load_browse()

    # -- small helpers
    def small(self, parent, text, command):
        return tk.Button(parent, text=text, command=command, bg="white", fg=PRIMARY,
                         activebackground="#f7eaea", activeforeground=PRIMARY,
                         font=(self.app.ui, 9), relief=tk.FLAT, borderwidth=0, padx=6, pady=2,
                         cursor="hand2", highlightthickness=1, highlightbackground=BORDER)

    def background(self, work, done):
        """Run work() in a thread; done(result, error) is called in the window's thread."""
        def run():
            try:
                self.jobs.put((done, work(), None))
            except Exception as e:                       # shown to the user, never fatal
                self.jobs.put((done, None, e))
        threading.Thread(target=run, daemon=True).start()

    def poll(self):
        if not self.win.winfo_exists():
            return
        try:
            while True:
                done, result, error = self.jobs.get_nowait()
                done(result, error)
        except queue.Empty:
            pass
        self.win.after(100, self.poll)

    def frame_image(self, t, width, name):
        png = Path(self.tmpdir.name) / f"{name}.png"
        video_cleanup.extract_frame(self.src, min(max(t, 0.0), max(self.duration - 0.05, 0)),
                                    png, width)
        img = tk.PhotoImage(file=str(png))
        self.images[name] = img                          # (a PhotoImage must be kept alive)
        return img

    # -- timeline
    def x_of(self, t):
        return 2 + (self.tl_w - 4) * t / max(self.duration, 0.1)

    def draw(self):
        c = self.canvas
        c.delete("all")
        c.create_rectangle(2, 10, self.tl_w - 2, 30, fill="#eeeeee", outline="")
        for b in self.breaks:
            chosen = b is self.sel
            c.create_rectangle(self.x_of(b[0]), 10, max(self.x_of(b[1]), self.x_of(b[0]) + 2), 30,
                               fill=PRIMARY, outline=NAVY if chosen else PRIMARY,
                               width=2 if chosen else 1)
        x = self.x_of(self.pos)
        c.create_line(x, 4, x, 36, fill="#0078d4", width=2)
        c.create_text(4, 38, text="0:00:00", anchor="w", font=(self.app.ui, 8), fill=MUTED)
        c.create_text(self.tl_w - 4, 38, text=video_cleanup.format_duration(self.duration),
                      anchor="e", font=(self.app.ui, 8), fill=MUTED)
        self.pos_label.configure(text=f"At {video_cleanup.format_time(self.pos)}")

    def on_resize(self, event):
        self.tl_w = max(event.width, 200)
        self.draw()

    def on_timeline(self, event):
        self.pos = min(max((event.x - 2) / (self.tl_w - 4), 0.0), 1.0) * self.duration
        self.draw()

    def move_pos(self, d):
        self.pos = min(max(self.pos + d, 0.0), self.duration)
        self.draw()
        self.load_browse()

    def load_browse(self):
        try:
            self.browse.configure(image=self.frame_image(self.pos, self.STEP_W, "browse"),
                                  width=0, height=0)
        except (video_cleanup.ProcessingError, tk.TclError) as e:
            self.msg.configure(text=f"Could not read a frame there: {e}"[:200])

    # -- the list of breaks
    def refresh_all(self):
        self.breaks.sort()
        self.tree.delete(*self.tree.get_children())
        for i, b in enumerate(self.breaks):
            self.tree.insert("", "end", iid=str(i), values=(
                video_cleanup.format_time(b[0]), video_cleanup.format_time(b[1]),
                f"{b[1] - b[0]:.1f} s"))
        if self.breaks:
            self.empty.place_forget()
        else:
            self.empty.place(relx=0.5, rely=0.5, anchor="center")
        total = sum(b[1] - b[0] for b in self.breaks)
        self.note.configure(text=f"{len(self.breaks)} break(s), {total:.0f} s removed"
                            if self.breaks else "Nothing will be removed")
        if self.sel in self.breaks:
            self.tree.selection_set(str(self.breaks.index(self.sel)))
        self.fill_edges()

    def on_pick(self, _event=None):
        sel = self.tree.selection()
        if sel and int(sel[0]) < len(self.breaks):
            self.sel = self.breaks[int(sel[0])]
            self.pos = self.sel[0]
            self.fill_edges()
            self.draw()
            self.load_browse()
            self.load_edges()

    def select(self, b):
        self.sel = b
        self.refresh_all()
        self.draw()
        self.load_edges()

    def fill_edges(self):
        for k, var in enumerate(self.edge_vars):
            var.set(video_cleanup.format_time(self.sel[k]) if self.sel in self.breaks else "")

    def load_edges(self):
        """Show the frame 0.1 s before and after each edge of the selected break."""
        for k in (0, 1):
            for j, d in enumerate((-0.1, 0.1)):
                label = self.thumbs[k][j]
                if self.sel not in self.breaks:
                    label.configure(image="", width=self.THUMB_W // 8, height=6)
                    continue
                try:
                    label.configure(image=self.frame_image(self.sel[k] + d, self.THUMB_W,
                                                           f"edge{k}{j}"), width=0, height=0)
                except (video_cleanup.ProcessingError, tk.TclError):
                    label.configure(image="", width=self.THUMB_W // 8, height=6)

    # -- editing
    def new_break(self):
        end = min(self.pos + 30.0, self.duration)
        if end - self.pos < 0.5:
            self.msg.configure(text="Too close to the end of the file for a break.")
            return
        b = [self.pos, end]
        self.breaks.append(b)
        self.msg.configure(text="")
        self.select(b)

    def remove_break(self):
        if self.sel in self.breaks:
            self.breaks.remove(self.sel)
            self.sel = self.breaks[0] if self.breaks else None
            self.select(self.sel)

    def start_over(self):
        """Back to the file's own ad chapters."""
        chapters, duration = video_cleanup.get_chapters(self.src)
        rx = re.compile(self.pattern, re.I)
        self.breaks = video_cleanup.ad_spans(chapters, lambda t: bool(rx.search(t)))
        self.sel = self.breaks[0] if self.breaks else None
        self.select(self.sel)

    def set_edge(self, k, t):
        if self.sel not in self.breaks:
            self.msg.configure(text="Pick a break in the list, or make a new one, first.")
            return
        t = min(max(t, 0.0), self.duration)
        other = self.sel[1 - k]
        if (k == 0 and t > other - 0.1) or (k == 1 and t < other + 0.1):
            self.msg.configure(text="The break must start before it ends.")
            self.fill_edges()
            return
        self.msg.configure(text="")
        self.sel[k] = t
        self.refresh_all()
        self.draw()
        self.load_edges()

    def nudge(self, k, d):
        if self.sel in self.breaks:
            self.set_edge(k, self.sel[k] + d)
            self.pos = self.sel[k]
            self.draw()
            self.load_browse()

    def typed(self, k):
        if self.sel not in self.breaks:
            return
        try:
            t = video_cleanup.parse_time(self.edge_vars[k].get())
        except ValueError:
            self.msg.configure(text="Type a time such as 1:02:03.5, 62:03 or 3723.5.")
            return
        if abs(t - self.sel[k]) > 0.05:
            self.set_edge(k, t)

    def snap(self, k):
        """Move an edge to the middle of the nearest black, silent gap within 30 s."""
        if self.sel not in self.breaks:
            return
        b, t = self.sel, self.sel[k]
        self.msg.configure(text="Looking for a black, silent gap…")

        def done(seams, error):
            if error is not None or b not in self.breaks:
                self.msg.configure(text="Could not look for a gap." if error else "")
                return
            if not seams:
                self.msg.configure(text="No black, silent gap within 30 s of this edge.")
                return
            best = min(seams, key=lambda x: 0 if x[0] <= t <= x[1]
                       else min(abs(x[0] - t), abs(x[1] - t)))
            self.msg.configure(text="")
            self.sel = b
            self.set_edge(k, (best[0] + best[1]) / 2)
        self.background(lambda: video_cleanup.find_seams(
            self.src, max(t - video_cleanup.SEAM_WINDOW, 0), min(t + video_cleanup.SEAM_WINDOW, self.duration)), done)

    def commit(self):
        spans = video_cleanup.clean_marks(self.breaks, self.duration)
        self.on_done([[round(a, 3), round(b, 3)] for a, b in spans])
        self.close()

    def close(self):
        self.tmpdir.cleanup()
        self.win.destroy()


class CropPreview:
    """A window showing one frame of a video, with the crop drawn on it. Use the slider to
    pick the frame, type pixel values (or press Detect), then Use these values."""

    MAX_W = 760

    def __init__(self, app, src, panel=None):
        self.app, self.src = app, Path(src)
        self.panel = panel or app.panel        # the crop fields it fills in
        self.vinfo, self.duration, self.ranges = video_cleanup.describe_video(self.src)
        self.w0, self.h0 = int(self.vinfo["width"]), int(self.vinfo["height"])
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.image = None
        ui = app.ui
        self.win = win = tk.Toplevel(app.root)
        win.title("Crop preview")
        win.configure(bg="white")
        win.transient(app.root)
        win.protocol("WM_DELETE_WINDOW", self.close)

        tk.Label(win, text=f"{self.src.name}   ({self.w0}x{self.h0})", font=(ui, 11),
                 fg=NAVY, bg="white").pack(anchor="w", padx=15, pady=(12, 6))
        self.shown_w = min(self.MAX_W, self.w0)
        self.scale = self.shown_w / self.w0
        self.shown_h = round(self.h0 * self.scale)
        self.canvas = tk.Canvas(win, width=self.shown_w, height=self.shown_h, bg="#222222",
                                highlightthickness=1, highlightbackground=BORDER)
        self.canvas.pack(padx=15)

        row = tk.Frame(win, bg="white")
        row.pack(fill=tk.X, padx=15, pady=(8, 0))
        tk.Label(row, text="Frame at", font=(ui, 10), fg=MUTED, bg="white").pack(side=tk.LEFT)
        self.v_time = tk.DoubleVar(value=self.duration / 2)
        self.slider = ttk.Scale(row, from_=0, to=max(self.duration - 1, 0.1),
                                variable=self.v_time, command=self.on_slide)
        self.slider.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)
        self.slider.bind("<ButtonRelease-1>", lambda e: self.load_frame())
        self.slider.bind("<KeyRelease>", lambda e: self.load_frame())
        self.time_label = tk.Label(row, text="", font=(ui, 10), fg=MUTED, bg="white", width=9)
        self.time_label.pack(side=tk.LEFT)

        fields = tk.Frame(win, bg="white")
        fields.pack(fill=tk.X, padx=15, pady=(10, 0))
        self.vars = {}
        for side in SIDES:
            try:
                start = int(self.panel.v_crop[side].get()) if self.panel.v_crop_on.get() else 0
            except ValueError:
                start = 0
            self.vars[side] = tk.StringVar(value=str(start))
            self.vars[side].trace_add("write", lambda *a: self.draw())
            tk.Label(fields, text=side.capitalize(), font=(ui, 10), fg=MUTED,
                     bg="white").pack(side=tk.LEFT, padx=(0, 3))
            ttk.Entry(fields, textvariable=self.vars[side], width=6,
                      font=(ui, 11)).pack(side=tk.LEFT, padx=(0, 12))
        self.btn_detect = app.button(fields, "Detect borders", self.detect, primary=False)
        self.btn_detect.pack(side=tk.LEFT)
        self.result = tk.StringVar(value="Detection finds borders that never change (black bars, static margins). "
                                   "Check the outline, or type the pixels yourself.")
        tk.Label(win, textvariable=self.result, font=(ui, 10), fg=MUTED, bg="white",
                 wraplength=self.shown_w, justify="left").pack(anchor="w", padx=15, pady=(8, 0))

        buttons = tk.Frame(win, bg="white")
        buttons.pack(fill=tk.X, padx=15, pady=12)
        app.button(buttons, "Use these values", self.apply).pack(side=tk.RIGHT)
        app.button(buttons, "Cancel", self.close, primary=False).pack(side=tk.RIGHT, padx=(0, 10))

        win.update_idletasks()
        win.grab_set()
        self.load_frame()

    # -- frame and outline
    def on_slide(self, _value=None):
        t = self.v_time.get()
        self.time_label.configure(text=f"{int(t // 60)}:{t % 60:04.1f}")

    def load_frame(self):
        self.on_slide()
        png = Path(self.tmpdir.name) / "frame.png"
        try:
            video_cleanup.extract_frame(self.src, self.v_time.get(), png, self.shown_w)
            self.image = tk.PhotoImage(file=str(png))
        except (video_cleanup.ProcessingError, tk.TclError) as e:
            self.result.set(f"Could not read a frame: {e}")
            return
        self.draw()

    def values(self):
        try:
            vals = [max(int(self.vars[side].get().strip() or "0"), 0) for side in SIDES]
        except ValueError:
            return None
        return vals

    def draw(self):
        c = self.canvas
        c.delete("all")
        if self.image:
            c.create_image(0, 0, image=self.image, anchor="nw")
        vals = self.values()
        if vals is None:
            return
        k = self.scale
        l, r, t, b = (round(v * k) for v in vals)
        W, H = self.shown_w, self.shown_h
        for box in ((0, 0, l, H), (W - r, 0, W, H), (l, 0, W - r, t), (l, H - b, W - r, H)):
            if box[2] > box[0] and box[3] > box[1]:
                c.create_rectangle(*box, fill="black", stipple="gray50", outline="")
        c.create_rectangle(l, t, max(W - r, l + 1), max(H - b, t + 1), outline="#ffd400",
                           width=2, dash=(6, 3))

    def detect(self):
        self.win.configure(cursor="watch")
        self.win.update_idletasks()
        try:
            notes = []
            found = video_cleanup.detect_crop(self.src, self.vinfo, self.ranges, log=notes.append)
        except video_cleanup.ProcessingError as e:
            self.win.configure(cursor="")
            messagebox.showerror("Detection failed", str(e), parent=self.win)
            return
        self.win.configure(cursor="")
        for side, v in zip(SIDES, found):
            self.vars[side].set(str(v))
        if notes:
            self.result.set("Detection ignored: " + notes[0])
            return
        self.result.set("No unchanging borders found." if not any(found) else
                        "Found unchanging borders: left %d, right %d, top %d, bottom %d." % found)

    def apply(self):
        vals = self.values()
        if vals is None:
            messagebox.showerror("Invalid crop", "Enter whole numbers of pixels (0 or more).",
                                 parent=self.win)
            return
        if vals[0] + vals[1] >= self.w0 - 16 or vals[2] + vals[3] >= self.h0 - 16:
            messagebox.showerror("Invalid crop", "That crop leaves too little picture.",
                                 parent=self.win)
            return
        for side, v in zip(SIDES, vals):
            self.panel.v_crop[side].set(str(v))
        self.panel.v_crop_on.set(any(vals))
        self.panel.v_auto.set(False)
        self.panel.sync()
        self.close()

    def close(self):
        self.win.grab_release()
        self.win.destroy()
        self.tmpdir.cleanup()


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
