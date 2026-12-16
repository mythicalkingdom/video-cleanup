#!/usr/bin/env python3
"""Remove advertisement chapters (and optionally a banner at the start / tail at the
end) from MP4 files.

Everything is stream-copied except the short stretch (usually well under a second)
between a cut and the nearest keyframe, which is re-encoded so the cut is exact.
With --keyframe-cuts nothing is ever re-encoded (cuts then land on keyframes, so a
little of the ad may remain). --skip-start/--skip-end always cut on a keyframe.

Usage:
    video_cleanup.py INPUT [INPUT ...] [-o OUTDIR] [-r] [--subtitles]
                 [--skip-start SEC] [--skip-end SEC] [--keyframe-cuts]
                 [--crop-left PX] [--crop-right PX] [--crop-top PX] [--crop-bottom PX]
                 [--reencode] [--quality CRF] [-p PATTERN] [--dry-run]

INPUT is a video file, or a folder (video files directly inside it; with -r also all
subfolders). Output is written as "<name> (no ads).mp4" (or "<name> (trimmed).mp4"
when no ad was removed) beside the input, or in OUTDIR (keeping the subfolder layout
with -r; "<name> (cropped).mp4" / "<name> (reencoded).mp4" if only that was done). An
existing file is never overwritten: " (1)", " (2)" ... is appended. Requires ffmpeg and
ffprobe on PATH.

Cropping (--crop-left/right/top/bottom, in pixels) and --reencode re-encode the whole video
(libx264, CRF 18 unless --quality says otherwise), so they take minutes instead of
seconds; the audio is still copied.

The functions here are also used by video_cleanup_gui.py.
"""
import argparse
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

DEFAULT_PATTERN = r"^\s*ad(vert(isement|ising)?)?s?\s*$"
VIDEO_EXTS = {".mp4", ".m4v", ".mov", ".mkv"}
OUT_SUFFIXES = (" (no ads)", " (trimmed)", " (cropped)", " (reencoded)")
OUT_RX = re.compile(r" \((no ads|trimmed|cropped|reencoded)\)( \(\d+\))?$")   # names we produce ourselves
TEXT_SUB_CODECS = {"mov_text", "subrip", "srt", "ass", "ssa", "webvtt", "text"}
EPS = 0.005   # seconds of slack around keyframe boundaries
BASE = 1.0    # pieces are written BASE seconds late so no timestamp goes negative
              # (the muxer would silently shift a piece with negative timestamps)


class DependencyError(Exception):
    """ffmpeg / ffprobe missing or unusable."""


class ProcessingError(Exception):
    """A file could not be processed (message is suitable for showing to the user)."""


@dataclass
class Options:
    exact: bool = True            # re-encode the bits next to cuts (False = --keyframe-cuts)
    skip_start: float = 0         # seconds, cut at nearest keyframe (0 = off)
    skip_end: float = 0
    subtitles: bool = False       # carry text subtitles over, re-timed
    pattern: str = DEFAULT_PATTERN
    dry_run: bool = False
    crop_left: int = 0            # pixels to remove from each side (re-encodes the whole video)
    crop_right: int = 0
    crop_top: int = 0
    crop_bottom: int = 0
    reencode: bool = False        # re-encode the whole video (always done when cropping)
    quality: int | None = None    # x264 CRF 0-51 (lower = better, bigger); None = automatic

    @property
    def crop_active(self):
        return bool(self.crop_left or self.crop_right or self.crop_top or self.crop_bottom)


# ---------------------------------------------------------------- tools

def _app_dirs():
    """Folders where a bundled / side-by-side ffmpeg may live (besides PATH)."""
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
        extra = [Path(sys._MEIPASS)] if hasattr(sys, "_MEIPASS") else []
    else:
        base, extra = Path(__file__).resolve().parent, []
    return [*extra, base, base / "ffmpeg", base / "ffmpeg" / "bin"]


@functools.lru_cache(maxsize=None)
def find_tool(name):
    """Path of ffmpeg/ffprobe: on PATH, else next to this program. None if not found."""
    found = shutil.which(name)
    if found:
        return found
    exe = name + (".exe" if os.name == "nt" else "")
    for d in _app_dirs():
        if (d / exe).is_file():
            return str(d / exe)
    return None


def check_dependencies(exact=True):
    """Raise DependencyError with a helpful message if ffmpeg/ffprobe can't be used."""
    missing = [t for t in ("ffmpeg", "ffprobe") if find_tool(t) is None]
    if missing:
        raise DependencyError(
            f"{' and '.join(missing)} not found.\n"
            "This program needs FFmpeg (it includes ffprobe). Install it, then start this "
            "program again:\n"
            "  Windows:  winget install Gyan.FFmpeg   (or download from https://ffmpeg.org)\n"
            "  Debian/Ubuntu:  sudo apt install ffmpeg\n"
            "  macOS (Homebrew):  brew install ffmpeg\n"
            "Or put ffmpeg and ffprobe in the same folder as this program.")
    if exact:
        try:
            enc = _run(["ffmpeg", "-hide_banner", "-encoders"])
        except ProcessingError:
            enc = ""
        if "libx264" not in enc:
            raise DependencyError(
                "Your ffmpeg was built without the libx264 encoder, which exact cuts need.\n"
                "Install a full ffmpeg build, or use keyframe cuts (--keyframe-cuts).")


# Windows: don't flash a console window for every ffmpeg/ffprobe call from the GUI
_NO_WINDOW = ({"creationflags": subprocess.CREATE_NO_WINDOW}
              if sys.platform == "win32" else {})


def _run(cmd, cwd=None):
    exe = find_tool(cmd[0]) or cmd[0]
    # utf-8 explicitly: the Windows default code page can't decode ffprobe's output;
    # stdin=DEVNULL: a windowed (no console) app has no valid stdin to hand down
    r = subprocess.run([exe, *cmd[1:]], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", stdin=subprocess.DEVNULL, cwd=cwd, **_NO_WINDOW)
    if r.returncode:
        tail = r.stderr.strip()[-600:] or f"exit code {r.returncode}"
        raise ProcessingError(f"{cmd[0]} failed: {tail}")
    return r.stdout


def run_ffmpeg(*args, cwd=None):
    _run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args], cwd=cwd)


_PROGRESS_KEYS = {"frame", "fps", "bitrate", "total_size", "out_time_us", "out_time_ms",
                  "out_time", "dup_frames", "drop_frames", "speed", "progress"}


def run_ffmpeg_progress(*args, on_time=None, cwd=None):
    """Like run_ffmpeg, but calls on_time(seconds_of_output_done) while ffmpeg works."""
    cmd = [find_tool("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
           "-y", "-progress", "pipe:1", "-nostats", *args]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                         cwd=cwd, **_NO_WINDOW)
    errors = []
    for line in p.stdout:
        key, _, value = line.strip().partition("=")
        if key == "out_time_us":
            try:
                if on_time:
                    on_time(int(value) / 1e6)
            except ValueError:
                pass                       # "N/A" before the first frame
        elif key not in _PROGRESS_KEYS and not key.startswith("stream_") and line.strip():
            errors.append(line.strip())
    if p.wait():
        raise ProcessingError("ffmpeg failed: " + ("\n".join(errors[-8:])[-600:] or
                                                   f"exit code {p.returncode}"))


def crop_filter(opts, vinfo, log):
    """(ffmpeg crop filter, (width, height)) for the pixel crops. The left/top crop is
    rounded down to an even number and the result is made even in size, as the 4:2:0
    pixel format H.264 needs."""
    w0, h0 = int(vinfo.get("width") or 0), int(vinfo.get("height") or 0)
    if not (w0 and h0):
        raise ProcessingError("can't read the video size to crop it")
    l, r, t, b = opts.crop_left, opts.crop_right, opts.crop_top, opts.crop_bottom
    if l % 2 or t % 2:
        l, t = l - l % 2, t - t % 2
        log(f"    note: left/top crop rounded down to even numbers ({l}, {t}) "
            "(chroma subsampling)")
    w, h = w0 - l - r, h0 - t - b
    if w % 2:
        r, w = r + 1, w - 1
        log("    note: one more pixel cropped from the right (the width must be even)")
    if h % 2:
        b, h = b + 1, h - 1
        log("    note: one more pixel cropped from the bottom (the height must be even)")
    if w < 16 or h < 16:
        raise ProcessingError(f"that crop leaves too little picture (width {max(w, 0)}, "
                              f"height {max(h, 0)} from {w0}x{h0})")
    return f"crop={w}:{h}:{l}:{t}", (w, h)


# ---------------------------------------------------------------- probing

def get_chapters(path):
    data = json.loads(_run(["ffprobe", "-v", "error", "-show_chapters", "-show_format",
                            "-of", "json", str(path)]))
    chapters = [(float(c["start_time"]), float(c["end_time"]),
                 c.get("tags", {}).get("title", "")) for c in data.get("chapters", [])]
    return chapters, float(data["format"]["duration"])


def probe_video(path):
    out = _run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                "stream=codec_name,profile,level,pix_fmt,width,height", "-of", "json",
                str(path)])
    streams = json.loads(out)["streams"]
    if not streams:
        raise ProcessingError("no video stream found")
    return streams[0]


def video_packets(path, t0, t1):
    """Video packets between t0-3 and t1+3 as sorted (pts, dts, is_key) tuples."""
    out = _run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "packet=pts_time,dts_time,flags", "-of", "csv=p=0",
                "-read_intervals", f"{max(t0 - 3, 0):.3f}%{t1 + 3:.3f}", str(path)])
    pkts = []
    for line in out.splitlines():
        parts = line.strip().split(",")
        if len(parts) >= 3 and parts[0] and parts[1]:
            pkts.append((float(parts[0]), float(parts[1]), "K" in parts[2]))
    return sorted(pkts)


def nearest_keyframe(path, t):
    """Presentation time of the keyframe closest to t (None if none found)."""
    keys = [p[0] for p in video_packets(path, t - 5, t + 5) if p[2]]
    return min(keys, key=lambda k: abs(k - t)) if keys else None


def head_info(path, s):
    """(first_is_key, key_pts): is the first frame at/after s a keyframe, and the pts
    of the first keyframe at/after s (the frame itself when first_is_key)."""
    pkts = [p for p in video_packets(path, s, s + 10) if p[0] >= s - 0.001]
    key = next((p for p in pkts if p[2]), None)
    return bool(pkts) and pkts[0][2], (key[0] if key else None)


def tail_info(path, e):
    """(pts, dts) of the last keyframe at or before e (+20 ms), else (None, None)."""
    keys = [p for p in video_packets(path, e - 10, e) if p[2] and p[0] <= e + 0.02]
    return (keys[-1][0], keys[-1][1]) if keys else (None, None)


# ---------------------------------------------------------------- planning

def keep_ranges(chapters, is_ad, duration):
    """Merge adjacent non-ad chapters into (start, end) ranges. Without chapters the
    whole file is one range."""
    if not chapters:
        return [(0.0, duration)]
    ranges = []
    for start, end, title in chapters:
        if is_ad(title):
            continue
        if ranges and abs(ranges[-1][1] - start) < 0.001:
            ranges[-1] = (ranges[-1][0], end)
        else:
            ranges.append((start, end))
    return ranges


def clip_ranges(ranges, lo, hi):
    out = [(max(s, lo), min(e, hi)) for s, e in ranges]
    return [(s, e) for s, e in out if e - s > 0.05]


def unique_path(path):
    """path, or "name (1).ext", "name (2).ext" ... if it already exists."""
    if not path.exists():
        return path
    n = 1
    while True:
        cand = path.with_name(f"{path.stem} ({n}){path.suffix}")
        if not cand.exists():
            return cand
        n += 1


# ---------------------------------------------------------------- subtitles

def subtitle_tracks(path):
    """Text subtitle streams of the file: list of (stream_index, language)."""
    data = json.loads(_run(["ffprobe", "-v", "error", "-select_streams", "s", "-show_entries",
                            "stream=index,codec_name:stream_tags=language", "-of", "json",
                            str(path)]))
    return [(s["index"], s.get("tags", {}).get("language", "und"))
            for s in data.get("streams", []) if s.get("codec_name") in TEXT_SUB_CODECS]


_TS = r"(\d+):(\d\d):(\d\d)[,.](\d{3})"
_CUE = re.compile(_TS + r"\s*-->\s*" + _TS + r"[^\n]*\n(.*?)(?:\n\s*\n|\Z)", re.S)


def parse_srt(text):
    sec = lambda h, m, s, ms: int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000
    return [(sec(*g[0:4]), sec(*g[4:8]), g[8].strip()) for g in _CUE.findall(text)]


def fmt_ts(t):
    ms = round(max(t, 0) * 1000)
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def retime_cues(cues, ranges, offset):
    """Keep only the cues inside the kept ranges, cut to them, and move them to where
    that part of the video ends up in the output (plus `offset` seconds)."""
    out, out_start = [], 0.0
    for s, e in ranges:
        for c0, c1, text in cues:
            a, b = max(c0, s), min(c1, e)
            if b - a >= 0.05 and text:
                out.append((a - s + out_start + offset, b - s + out_start + offset, text))
        out_start += e - s
    return out


def write_srt(cues, path):
    path.write_text("".join(f"{i}\n{fmt_ts(a)} --> {fmt_ts(b)}\n{t}\n\n"
                            for i, (a, b, t) in enumerate(cues, 1)), encoding="utf-8")


def build_subtitles(src, ranges, tmp, log):
    """Extract each text subtitle track, re-time it, return [(srt_path, language)]."""
    subs = []
    for idx, lang in subtitle_tracks(src):
        raw = tmp / f"sub{idx}_raw.srt"
        try:
            run_ffmpeg("-i", str(src), "-map", f"0:{idx}", "-c:s", "srt", str(raw))
        except ProcessingError:
            log(f"    warning: could not read subtitle track {idx}; skipping it")
            continue
        cues = retime_cues(parse_srt(raw.read_text(encoding="utf-8", errors="replace")),
                           ranges, BASE)      # BASE: the final mux shifts everything back
        out = tmp / f"sub{idx}.srt"
        write_srt(cues, out)
        subs.append((out, lang))
        log(f"    subtitles ({lang}): {len(cues)} cue(s) kept")
    return subs


# ---------------------------------------------------------------- cutting

def build_tracks(src, ranges, tmp, exact, vinfo, content_end, log, crop_vf=None,
                 progress=None, whole=False, quality=None):
    """Cut the kept ranges into a video track and an audio track (lists of MPEG-TS
    pieces whose timestamps are the originals minus the ad time removed before them).
    With whole=True (or a crop_vf) every kept range is re-encoded in one pass, through the
    crop filter if there is one, cut exactly; progress(fraction) is then called as it goes.
    quality is the x264 CRF (automatic: 18 for a whole video, 14 for the short stretches
    next to cuts). Returns (video, audio pieces)."""
    whole = whole or bool(crop_vf)
    if exact and not whole and vinfo.get("codec_name") != "h264":
        log(f"    warning: video is {vinfo.get('codec_name')}, not h264; "
            "cutting on keyframes instead")
        exact = False

    vsegs, asegs = [], []
    removed = 0.0     # ad time removed before the current range

    def common(start, length):
        return ["-ss", f"{start:.6f}", "-t", f"{length:.6f}"]

    def stamps():
        return ["-copypriorss", "0", "-copyts", "-output_ts_offset", f"{BASE - removed:.6f}",
                "-muxdelay", "0", "-muxpreload", "0"]

    def video_copy(start, length):
        f = tmp / f"v{len(vsegs):03d}.ts"
        run_ffmpeg(*common(start, length), "-i", str(src), "-map", "0:v:0", "-an",
                   "-c:v", "copy", "-bsf:v", "h264_mp4toannexb", *stamps(), str(f))
        vsegs.append(f)

    # short stretches next to cuts: slow preset, very high quality (they are tiny);
    # a whole video: medium preset, CRF 18 (visually near-lossless, much faster)
    crf = quality if quality is not None else (18 if whole else 14)
    enc = ["-c:v", "libx264", "-preset", "medium" if whole else "slow", "-crf", str(crf),
           "-pix_fmt", vinfo.get("pix_fmt", "yuv420p"), "-fps_mode", "passthrough"]
    if vinfo.get("profile", "").lower() in ("baseline", "main", "high"):
        enc += ["-profile:v", vinfo["profile"].lower()]
    if str(vinfo.get("level", "")).isdigit() and int(vinfo["level"]) > 0:
        enc += ["-level:v", str(int(vinfo["level"]) / 10)]

    total = sum(e - s for s, e in ranges) or 1.0
    done = 0.0                                   # seconds of kept video encoded so far

    def video_encode(start, length, vf=None):
        f = tmp / f"v{len(vsegs):03d}.ts"
        args = [*common(start, length), "-i", str(src), "-map", "0:v:0", "-an",
                *(["-vf", vf] if vf else []), *enc, *stamps(), str(f)]
        if whole and progress:
            run_ffmpeg_progress(*args, on_time=lambda t: progress(
                min((done + min(t, length)) / total, 1.0)))
        else:
            run_ffmpeg(*args)
        vsegs.append(f)

    def audio_copy(s, e):
        f = tmp / f"a{len(asegs):03d}.ts"
        run_ffmpeg(*common(s, e - s), "-i", str(src), "-map", "0:a?", "-vn",
                   "-c:a", "copy", *stamps(), str(f))
        asegs.append(f)

    prev_end = 0.0
    for s, e in ranges:
        removed += s - prev_end
        prev_end = e
        audio_copy(s, e)                        # audio is cut by its own timestamps

        if whole:                               # re-encoding everything, so the cut is
            log(f"    re-encoding {s:.1f} -> {e:.1f} ({e - s:.0f}s)"   # exact here too
                + (" with crop" if crop_vf else "") + f", CRF {crf} ...")
            video_encode(s, e - s, crop_vf)
            done += e - s
            if progress:
                progress(min(done / total, 1.0))
            continue

        if not exact:
            video_copy(s, e - s)
            continue

        at_eof = e >= content_end - 0.001       # last range: copy video to the very end
        first_is_key, kp = head_info(src, s)
        tp, td = (None, None) if at_eof else tail_info(src, e)
        tail_encode = tp is not None and tp < e - 0.001   # last keyframe lies inside range

        if kp is None or kp >= e or (not at_eof and (tp is None or tp <= kp + 0.001)):
            log(f"    re-encoding {s:.3f} -> {e:.3f} ({e - s:.2f}s, no whole GOP inside)")
            video_encode(s, e - s)              # no complete GOP to copy
            continue
        if not first_is_key:
            log(f"    re-encoding {s:.3f} -> {kp:.3f} ({kp - s:.2f}s)")
            video_encode(s, kp - EPS - s)
        if at_eof:
            video_copy(kp - EPS, content_end + 60 - (kp - EPS))
        else:
            # copy whole GOPs up to (not including) the keyframe at tp; packets are
            # compared on dts, so stop just before that keyframe's dts
            video_copy(kp - EPS, (td - 0.001) - (kp - EPS))
            if tail_encode:
                log(f"    re-encoding {tp:.3f} -> {e:.3f} ({e - tp:.2f}s)")
                video_encode(tp - EPS, e - (tp - EPS))
    return vsegs, asegs


def process(src, outdir, opts, log=print, progress=None):
    """Process one file. Returns ("done", output_path), ("planned", None) for a dry run,
    or ("skipped", reason). Raises ProcessingError if something goes wrong.
    progress(fraction) is called while a cropped video is being re-encoded."""
    src, outdir = Path(src), Path(outdir)
    rx = re.compile(opts.pattern, re.I)
    is_ad = lambda title: bool(rx.search(title))
    chapters, duration = get_chapters(src)
    ads = [(s, e, t) for s, e, t in chapters if is_ad(t)]
    if (not ads and not opts.skip_start and not opts.skip_end and not opts.crop_active
            and not opts.reencode):
        log(f"{src.name}: no advertisement chapters, skipping")
        return "skipped", "no advertisement chapters"
    vinfo = probe_video(src)
    crop_vf, crop_size = (crop_filter(opts, vinfo, log) if opts.crop_active else (None, None))
    whole = opts.reencode or bool(crop_vf)       # the whole video is re-encoded
    if whole and not opts.exact:
        log("    note: the whole video is re-encoded, and its cuts are exact (keyframe cuts "
            "are not used)")

    ranges = keep_ranges(chapters, is_ad, duration)
    content_end = chapters[-1][1] if chapters else duration   # chapters mark where content ends
    lo, hi = 0.0, content_end
    if opts.skip_start:
        lo = nearest_keyframe(src, opts.skip_start)
        if lo is None:
            log(f"{src.name}: no keyframe near {opts.skip_start}s, not skipping start")
            lo = 0.0
    if opts.skip_end:
        hi = nearest_keyframe(src, content_end - opts.skip_end)
        if hi is None:
            log(f"{src.name}: no keyframe near the end, not skipping end")
            hi = content_end
    ranges = clip_ranges(ranges, lo, hi)
    if not ranges:
        log(f"{src.name}: nothing left to keep, skipping")
        return "skipped", "nothing left to keep"

    removed = content_end - sum(e - s for s, e in ranges)
    log(f"{src.name}: {len(ads)} ad chapter(s)"
        + (f", start cut at keyframe {lo:.3f}s" if opts.skip_start else "")
        + (f", end cut at keyframe {hi:.3f}s" if opts.skip_end else "")
        + f"; removing {removed:.1f}s, keeping {len(ranges)} segment(s)")
    if crop_vf:
        log(f"    crop: {vinfo['width']}x{vinfo['height']} -> {crop_size[0]}x{crop_size[1]} "
            f"({crop_vf})")
    if whole:
        crf = opts.quality if opts.quality is not None else 18
        log(f"    the whole video will be re-encoded (CRF {crf}), which takes a while")
    if opts.dry_run:
        for s, e in ranges:
            first_is_key, k = head_info(src, s)
            extra = (f" (re-encode {k - s:.2f}s to reach keyframe)"
                     if opts.exact and not first_is_key and k else "")
            log(f"    keep {s:.3f} -> {e:.3f}{extra}")
        return "planned", None

    outdir.mkdir(parents=True, exist_ok=True)
    suffix = (OUT_SUFFIXES[0] if ads else OUT_SUFFIXES[2] if crop_vf
              else OUT_SUFFIXES[3] if opts.reencode else OUT_SUFFIXES[1])
    dst = unique_path(outdir / f"{src.stem}{suffix}.mp4")
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpname:
            tmp = Path(tmpname)
            vsegs, asegs = build_tracks(src, ranges, tmp, opts.exact, vinfo, content_end,
                                        log, crop_vf, progress, whole, opts.quality)
            subs = build_subtitles(src, ranges, tmp, log) if opts.subtitles else []
            if opts.subtitles and not subs:
                log("    note: no text subtitle track found")
            # byte-wise TS concatenation keeps the timestamps assigned above; audio and
            # video are joined separately and then muxed, so each is cut exactly where
            # it should be
            # (run inside the temp folder with relative names, so the concat: URL has no
            # drive letters or backslashes)
            inputs = ["-copyts", "-i", "concat:" + "|".join(f.name for f in vsegs)]
            maps = ["-map", "0:v:0"]
            n = 1
            if asegs:
                inputs += ["-copyts", "-i", "concat:" + "|".join(f.name for f in asegs)]
                maps += ["-map", f"{n}:a"]
                n += 1
            sub_args = []
            for k, (srt, lang) in enumerate(subs):
                inputs += ["-i", srt.name]
                maps += ["-map", f"{n}:0"]
                sub_args += [f"-metadata:s:s:{k}", f"language={lang}"]
                n += 1
            if subs:
                sub_args = ["-c:s", "mov_text", *sub_args]
            run_ffmpeg(*inputs, *maps, "-output_ts_offset", f"{-BASE:.6f}", "-c", "copy",
                       *sub_args, "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart",
                       str(dst.resolve()), cwd=tmp)
    except BaseException:
        dst.unlink(missing_ok=True)             # never leave a half-written file behind
        raise
    log(f"    -> {dst}")
    return "done", dst


# ---------------------------------------------------------------- CLI

def gather_inputs(paths, recursive=False):
    """Expand files/folders into [(file, rel_dir)]. rel_dir is the file's folder relative
    to the folder it was found in (Path('.') for single files and top-level files)."""
    items = []
    for p in map(Path, paths):
        if p.is_dir():
            walker = p.rglob("*") if recursive else p.iterdir()
            found = sorted(f for f in walker
                           if f.is_file() and f.suffix.lower() in VIDEO_EXTS
                           and not f.name.startswith(".") and not OUT_RX.search(f.stem))
            if not found:
                print(f"{p}: no video files found", file=sys.stderr)
            items += [(f, f.parent.relative_to(p)) for f in found]
        elif p.is_file():
            items.append((p, Path(".")))
        else:
            print(f"{p}: no such file or folder", file=sys.stderr)
    return items


def crf_value(text):
    value = int(text)
    if not 0 <= value <= 51:
        raise argparse.ArgumentTypeError("must be between 0 and 51")
    return value


def nonneg_int(text):
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return value


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inputs", nargs="+", type=Path, metavar="INPUT",
                    help="video file, or folder containing video files")
    ap.add_argument("-o", "--output-dir", "--outdir", dest="outdir", type=Path,
                    help="folder for the output files (created if needed; default: beside each input)")
    ap.add_argument("-r", "--recursive", action="store_true",
                    help="also process video files in subfolders of any folder given")
    ap.add_argument("--subtitles", action="store_true",
                    help="carry text subtitles into the output (re-timed to match the cuts)")
    ap.add_argument("--skip-start", type=float, default=0, metavar="SEC",
                    help="drop the first ~SEC seconds, cutting at the nearest keyframe")
    ap.add_argument("--skip-end", type=float, default=0, metavar="SEC",
                    help="drop the last ~SEC seconds, cutting at the nearest keyframe")
    for side in ("left", "right", "top", "bottom"):
        ap.add_argument(f"--crop-{side}", type=nonneg_int, default=0, metavar="PX",
                        help=f"crop PX pixels from the {side} edge (re-encodes the whole video)"
                        if side == "left" else f"crop PX pixels from the {side} edge")
    ap.add_argument("--reencode", action="store_true",
                    help="re-encode the whole video (libx264) instead of copying it; "
                         "slow, but the cuts are exact and the quality is uniform")
    ap.add_argument("--quality", type=crf_value, metavar="CRF",
                    help="x264 quality for everything that is re-encoded, 0-51: lower is "
                         "better and bigger (18 near-lossless, 23 x264's default). "
                         "Default: 18 for a whole video, 14 next to cuts")
    ap.add_argument("--keyframe-cuts", action="store_true",
                    help="never re-encode; cut ads on keyframes (a bit of ad may remain)")
    ap.add_argument("-p", "--pattern", default=DEFAULT_PATTERN,
                    help="regex (case-insensitive) matching ad chapter titles")
    ap.add_argument("-n", "--dry-run", action="store_true", help="show what would be kept")
    for stream in (sys.stdout, sys.stderr):      # e.g. cp1252 Windows consoles
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    if len(sys.argv) == 1:
        ap.print_help()
        sys.exit(0)
    args = ap.parse_args()

    opts = Options(exact=not args.keyframe_cuts, skip_start=args.skip_start,
                   skip_end=args.skip_end, subtitles=args.subtitles,
                   pattern=args.pattern, dry_run=args.dry_run,
                   crop_left=args.crop_left, crop_right=args.crop_right,
                   crop_top=args.crop_top, crop_bottom=args.crop_bottom,
                   reencode=args.reencode, quality=args.quality)
    try:
        re.compile(opts.pattern)
        check_dependencies(opts.exact or opts.crop_active or opts.reencode)
    except re.error as e:
        sys.exit(f"error: bad --pattern regex: {e}")
    except DependencyError as e:
        sys.exit(f"error: {e}")

    items = gather_inputs(args.inputs, args.recursive)
    if not items:
        sys.exit("error: no input files")
    ok = True
    for src, rel in items:
        outdir = args.outdir / rel if args.outdir else src.parent
        try:
            process(src, outdir, opts)
        except ProcessingError as e:
            print(f"{src.name}: failed: {e}", file=sys.stderr)
            ok = False
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
