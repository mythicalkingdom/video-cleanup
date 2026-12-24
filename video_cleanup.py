#!/usr/bin/env python3
"""Remove advertisement chapters (and optionally a banner at the start / tail at the
end) from MP4 files.

Everything is stream-copied except the short stretch (usually well under a second)
between a cut and the nearest keyframe, which is re-encoded so the cut is exact.
With --keyframe-cuts nothing is ever re-encoded (cuts then land on keyframes, so a
little of the ad may remain). --skip-start/--skip-end always cut on a keyframe.

Usage:
    video_cleanup.py INPUT [INPUT ...] [-o OUTDIR] [-r] [--subtitles]
                 [--keep-ads] [--skip-start SEC] [--skip-end SEC] [--keyframe-cuts]
                 [--crop-left PX] [--crop-right PX] [--crop-top PX] [--crop-bottom PX]
                 [--auto-crop] [--max-height PX] [--codec h264|h265] [--preset NAME]
                 [--list-titles] [--title N|N,N|all] [--audio-track N]
                 [--deinterlace auto|off|always]
                 [--reencode] [--quality CRF] [-p PATTERN] [--dry-run] [--check-marks]
                 [--detect] [--cut START-END]
                 [--recognise] [--remember-ads] [--ads-library FILE]

INPUT is a video file, or a folder (video files directly inside it; with -r also all
subfolders). Output is written as "<name> (no ads).mp4" (or "<name> (trimmed).mp4"
when no ad was removed) beside the input, or in OUTDIR (keeping the subfolder layout
with -r; "<name> (cropped).mp4" / "<name> (reencoded).mp4" if only that was done). An
existing file is never overwritten: " (1)", " (2)" ... is appended. Requires ffmpeg and
ffprobe on PATH.

Cropping (--crop-left/right/top/bottom, in pixels) and --reencode re-encode the whole video
(libx264, CRF 18 unless --quality says otherwise), so they take minutes instead of
seconds; the audio is still copied. --auto-crop, --max-height and --codec h265 do the same.
Chapters (without the ads) and the file's tags are kept in the output.

A DVD (an .iso file, a folder holding VIDEO_TS, or a drive) is converted to MP4 with a full
re-encode: --list-titles shows what is on it, --title picks titles (default: the longest),
and the crop, scale, codec, quality and preset options apply. Output is
"<disc> - title NN.mp4". Needs ffmpeg 7.1+ with libdvdnav; copy-protected discs also
need libdvdcss.

The functions here are also used by video_cleanup_gui.py.
"""
import argparse
import base64
import binascii
import functools
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path

__version__ = "1.6.0"      # the one place the version is set; releases are tagged v<this>
DEFAULT_PATTERN = r"^\s*ad(vert(isement|ising)?)?s?\s*$"
VIDEO_EXTS = {".mp4", ".m4v", ".mov", ".mkv"}
PRESETS = ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow",
           "slower", "veryslow")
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


class Cancelled(Exception):
    """The caller asked to stop while a file was being processed (see set_cancel)."""


_CANCEL = None


def set_cancel(event):
    """Give the threading.Event that stops the running ffmpeg as soon as it is set; the file
    being made is then discarded and Cancelled is raised. None turns this off."""
    global _CANCEL
    _CANCEL = event


def _watch(p):
    """Kill the process p the moment the cancel event is set."""
    event = _CANCEL
    if event is None:
        return

    def guard():
        while p.poll() is None:
            if event.wait(0.2):
                p.kill()
                return
    threading.Thread(target=guard, daemon=True).start()


def _check_cancel():
    if _CANCEL is not None and _CANCEL.is_set():
        raise Cancelled("cancelled")


def human_size(n):
    """Bytes as text: 850 MB, 1.4 GB."""
    for unit, size in (("GB", 1e9), ("MB", 1e6)):
        if n >= size:
            return f"{n / size:.1f} {unit}" if unit == "GB" else f"{n / size:.0f} {unit}"
    return f"{n / 1e3:.0f} kB"


def check_space(needs, margin=1.05):
    """needs: [(folder, bytes)]. Raises ProcessingError if a drive would run out of room;
    folders on the same drive are added together. A folder that doesn't exist yet counts as
    its nearest existing parent."""
    by_drive = {}
    for folder, need in needs:
        f = Path(folder).resolve()
        while not f.exists() and f != f.parent:
            f = f.parent
        entry = by_drive.setdefault(os.stat(f).st_dev, [f, 0])
        entry[1] += need
    for f, need in by_drive.values():
        free = shutil.disk_usage(f).free
        if free < need * margin:
            raise ProcessingError(f"not enough free space on {f}: about {human_size(need)} "
                                  f"needed, {human_size(free)} free")


@dataclass
class Options:
    remove_ads: bool = True       # cut out the advertisement chapters (False = --keep-ads)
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
    quality: int | None = None    # x264/x265 CRF 0-51 (lower = better, bigger); None = automatic
    preset: str | None = None     # encoder speed preset (ultrafast ... veryslow); None = automatic
    codec: str = "h264"           # "h265" re-encodes the whole video as HEVC
    max_height: int = 0           # scale the whole video down to at most this height (0 = off)
    auto_crop: bool = False       # find the unchanging borders and crop them (re-encodes everything)
    hardware: str = "off"         # whole-video re-encodes: "off", "auto" or "nvenc"
    marks: list | None = None     # ad spans [[start, end], ...] in seconds that replace the file's
                                  # own ad chapters (None = use the chapters; [] = remove nothing)
    format: str = "mp4"           # output container: "mp4", "mkv", or "auto" (like the source)
    output_name: str = ""         # name for the output file (without .mp4); "" = automatic
    deinterlace: str = "auto"     # DVD only: "auto" (frames flagged interlaced), "always", "off"
    dvd_audio: int = 0            # DVD only: 0 = all audio tracks, k = only track k (1-based)

    @property
    def crop_active(self):
        return bool(self.crop_left or self.crop_right or self.crop_top or self.crop_bottom)

    @property
    def transforms(self):
        """True if any option asks for the whole video to be re-encoded."""
        return (self.reencode or self.crop_active or self.auto_crop or self.max_height > 0
                or self.codec == "h265")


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


def check_dependencies(exact=True, hevc=False):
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
    if exact or hevc:
        try:
            enc = _run(["ffmpeg", "-hide_banner", "-encoders"])
        except ProcessingError:
            enc = ""
        if exact and "libx264" not in enc:
            raise DependencyError(
                "Your ffmpeg was built without the libx264 encoder, which exact cuts need.\n"
                "Install a full ffmpeg build, or use keyframe cuts (--keyframe-cuts).")
        if hevc and "libx265" not in enc:
            raise DependencyError(
                "Your ffmpeg was built without the libx265 encoder, which H.265 needs.\n"
                "Install a full ffmpeg build, or use H.264.")


# Windows: don't flash a console window for every ffmpeg/ffprobe call from the GUI
_NO_WINDOW = ({"creationflags": subprocess.CREATE_NO_WINDOW}
              if sys.platform == "win32" else {})


def _run(cmd, cwd=None, want_stderr=False, timeout=None):
    exe = find_tool(cmd[0]) or cmd[0]
    # utf-8 explicitly: the Windows default code page can't decode ffprobe's output;
    # stdin=DEVNULL: a windowed (no console) app has no valid stdin to hand down
    _check_cancel()
    with subprocess.Popen([exe, *cmd[1:]], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, encoding="utf-8", errors="replace",
                          stdin=subprocess.DEVNULL, cwd=cwd, **_NO_WINDOW) as p:
        _watch(p)
        try:
            out, err = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            raise
    _check_cancel()
    if p.returncode:
        tail = err.strip()[-600:] or f"exit code {p.returncode}"
        raise ProcessingError(f"{cmd[0]} failed: {tail}")
    return err if want_stderr else out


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
    _watch(p)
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
    code = p.wait()
    _check_cancel()
    if code:
        raise ProcessingError("ffmpeg failed: " + ("\n".join(errors[-8:])[-600:] or
                                                   f"exit code {code}"))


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


def default_crf(whole, codec):
    """CRF used when --quality is not given. x265 needs a higher number than x264 for the
    same look (22 is about as good as x264 at 18)."""
    if not whole:
        return 14             # the short stretches next to cuts: tiny, so very high quality
    return 22 if codec == "h265" else 18


FORMATS = ("mp4", "mkv", "auto")


def output_format(choice, src, disc=False, subtitles=False):
    """"mp4" or "mkv" for a format choice. "auto" follows the source: an .mkv file gives mkv,
    other files give mp4, and a disc gives mkv only if its subtitles are wanted (an MP4
    can't hold them)."""
    if choice == "auto":
        if disc:
            return "mkv" if subtitles else "mp4"
        return "mkv" if Path(src).suffix.lower() == ".mkv" else "mp4"
    return "mkv" if choice == "mkv" else "mp4"


HARDWARE = ("off", "auto", "nvenc")
# NVENC's presets p1 (fastest) to p7 (best) for our preset names
NVENC_PRESETS = {"ultrafast": "p1", "superfast": "p1", "veryfast": "p2", "faster": "p3",
                 "fast": "p4", "medium": "p5", "slow": "p6", "slower": "p7", "veryslow": "p7"}
# NVENC's -cq is not x264's CRF: measured on live-action footage, these offsets give about
# the same size and SSIM as the CPU encoder (H.264: x264 CRF 18 = cq 22; H.265: x265 CRF 22
# = cq 30)
NVENC_CQ_OFFSET = {"h264": 4, "h265": 8}


@functools.lru_cache(maxsize=None)
def hardware_encoders():
    """The hardware encoders that really work on this computer, as a frozenset of names
    such as "h264_nvenc". Each is tried on a tiny test picture, because ffmpeg lists
    encoders the machine has no hardware for."""
    try:
        listed = _run(["ffmpeg", "-hide_banner", "-encoders"], timeout=20)
    except (ProcessingError, subprocess.TimeoutExpired):
        return frozenset()
    working = set()
    for name in ("h264_nvenc", "hevc_nvenc"):
        if name not in listed:
            continue
        try:
            _run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-f", "lavfi",
                  "-i", "color=black:s=320x240:r=10:d=0.5", "-c:v", name, "-f", "null", "-"],
                 timeout=30)
            working.add(name)
        except (ProcessingError, subprocess.TimeoutExpired):
            pass
    return frozenset(working)


def pick_hardware(mode, codec, pix_fmt, log=None):
    """"nvenc" if the hardware encoder should be used for this re-encode, else "". `auto`
    uses it when it works; `nvenc` says so in the log when it can't be used."""
    if mode not in ("auto", "nvenc"):
        return ""
    name = f"{'hevc' if codec == 'h265' else 'h264'}_nvenc"
    why = None
    if name not in hardware_encoders():
        why = "no working NVIDIA encoder was found"
    elif pix_fmt not in ("yuv420p", "yuvj420p"):
        why = f"it does not handle {pix_fmt} pictures"
    if why:
        if mode == "nvenc" and log:
            log(f"    note: hardware encoding is not used: {why}; using the CPU encoder")
        return ""
    return "nvenc"


def encoder_args(vinfo, whole, quality, codec, preset, keep_profile=False, hw=""):
    """(ffmpeg encoder options, crf, preset). keep_profile copies the source's H.264 profile
    and level, so re-encoded stretches join copied ones. hw="nvenc" uses NVIDIA's encoder
    (only for whole videos): the CRF is translated to its -cq and the preset to p1-p7."""
    crf = quality if quality is not None else default_crf(whole, codec)
    speed = preset or ("medium" if whole else "slow")
    hevc = codec == "h265"
    if hw == "nvenc" and whole:
        cq = min(51, max(0, crf + NVENC_CQ_OFFSET[codec]))
        enc = ["-c:v", "hevc_nvenc" if hevc else "h264_nvenc",
               "-preset", NVENC_PRESETS.get(speed, "p5"), "-tune", "hq", "-rc", "vbr",
               "-cq", str(cq), "-b:v", "0", "-pix_fmt", "yuv420p"]
        if not hevc:
            enc += ["-profile:v", "high"]
        return enc, crf, speed
    enc = ["-c:v", "libx265" if hevc else "libx264", "-preset", speed, "-crf", str(crf),
           "-pix_fmt", vinfo.get("pix_fmt", "yuv420p")]
    if hevc:
        enc += ["-x265-params", "log-level=error"]
    elif keep_profile:
        if vinfo.get("profile", "").lower() in ("baseline", "main", "high"):
            enc += ["-profile:v", vinfo["profile"].lower()]
        if str(vinfo.get("level", "")).isdigit() and int(vinfo["level"]) > 0:
            enc += ["-level:v", str(int(vinfo["level"]) / 10)]
    return enc, crf, speed


def scale_filter(max_height):
    """Scale down (never up) to at most max_height, keeping the aspect ratio."""
    return f"scale=-2:'min(ih,{int(max_height)})':flags=lanczos"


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


def get_tags(path):
    """Global metadata tags of the file (title, artist, ... minus ones the muxer rewrites)."""
    data = json.loads(_run(["ffprobe", "-v", "error", "-show_entries", "format_tags",
                            "-of", "json", str(path)]))
    skip = {"major_brand", "minor_version", "compatible_brands", "encoder"}
    return {k: v for k, v in data.get("format", {}).get("tags", {}).items()
            if k.lower() not in skip}


def describe_video(path, pattern=DEFAULT_PATTERN):
    """(video info, duration, kept ranges) for the GUI's crop preview."""
    chapters, duration = get_chapters(path)
    rx = re.compile(pattern, re.I)
    return (probe_video(path), duration,
            keep_ranges(chapters, lambda t: bool(rx.search(t)), duration))


def extract_frame(src, t, dst, max_width=None):
    """Save the frame at time t as a PNG (scaled down to max_width if given)."""
    vf = ["-vf", f"scale='min({int(max_width)},iw)':-1"] if max_width else []
    run_ffmpeg("-ss", f"{max(t, 0):.3f}", "-i", str(src), "-frames:v", "1", *vf, str(dst))


_CROP_RX = re.compile(r"crop=(\d+):(\d+):(\d+):(\d+)")


def detect_crop(src, vinfo, ranges, samples=20, log=None, in_args=()):
    """Find the borders of the picture that never change (black bars, but also static
    margins such as the page around a screen capture). Three frames, half a second apart,
    are taken at each of `samples` points spread evenly over the kept ranges, and every
    frame is compared with the next one: the difference is black wherever the two are
    identical. Frames from different points are minutes apart and show different scenes, so
    real picture differs between them while a margin stays the same, even if the picture
    itself is still for a while; the frames within a point catch motion. The area that
    differs in any pair is the picture; returns (left, right, top, bottom) in pixels.
    A result that would remove more than a third of the width or of the height is not
    trusted: (0, 0, 0, 0) comes back and log(message), if given, says what was found."""
    w0, h0 = int(vinfo["width"]), int(vinfo["height"])
    total = sum(e - s for s, e in ranges)
    src = os.path.abspath(src)                    # ffmpeg runs in another folder below
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpname:
        tmp, n = Path(tmpname), 0
        for i in range(samples):
            pos = (i + 0.5) / samples * total
            for s, e in ranges:                   # map into the kept ranges
                if pos < e - s:
                    t = s + pos
                    break
                pos -= e - s
            else:
                continue
            try:
                run_ffmpeg("-ss", f"{t:.3f}", *in_args, "-i", str(src), "-frames:v", "3", "-an",
                           "-vf", "fps=2,format=gray", "-start_number", str(n),
                           "f%04d.png", cwd=tmp)
            except ProcessingError:
                continue                          # e.g. a seek past the last frame
            n = len(list(tmp.glob("f*.png")))
        if n < 2:
            if log:
                log("could not read enough pictures from the video to look for borders")
            return 0, 0, 0, 0
        err = None
        outliers = True                           # older ffmpeg builds lack max_outliers
        while err is None:
            vf = ("tblend=all_mode=difference,cropdetect=limit=6:round=2:reset=0"
                  + (":max_outliers=4" if outliers else ""))
            try:
                err = _run(["ffmpeg", "-hide_banner", "-nostdin", "-framerate", "1", "-i",
                            "f%04d.png", "-vf", vf, "-f", "null", "-"], cwd=tmp,
                           want_stderr=True)
            except ProcessingError:
                if not outliers:
                    raise
                outliers = False                  # retry without that option
    hits = _CROP_RX.findall(err)
    if not hits:
        return 0, 0, 0, 0                         # nothing differed at all
    w, h, x, y = map(int, hits[-1])
    if w < 16 or h < 16:
        return 0, 0, 0, 0
    sides = [x, w0 - x - w, y, h0 - y - h]
    if sides[0] + sides[1] > w0 / 3 or sides[2] + sides[3] > h0 / 3:
        if log:
            log(f"found left {sides[0]}, right {sides[1]}, top {sides[2]}, bottom {sides[3]}, "
                "but that removes more than a third of the picture, so it is ignored "
                "(give the crop sizes yourself if it is right)")
        return 0, 0, 0, 0
    return tuple(v if v >= 2 else 0 for v in sides)       # ignore 1-pixel noise


def retime_chapters(chapters, ranges, is_ad):
    """The non-ad chapters as they sit in the output: clipped to the kept ranges and
    shifted by the time removed before them. Pieces of one chapter split by an ad are
    joined again."""
    out, cum = [], 0.0
    for rs, re_ in ranges:
        for cs, ce, title in chapters:
            if is_ad(title):
                continue
            lo, hi = max(cs, rs), min(ce, re_)
            if hi - lo > 0.001:
                a, b = cum + lo - rs, cum + hi - rs
                if out and out[-1][2] == title and abs(out[-1][1] - a) < 0.01:
                    out[-1] = (out[-1][0], b, title)
                else:
                    out.append((a, b, title))
        cum += re_ - rs
    return out


def write_ffmetadata(path, tags, chapters):
    """Write tags and chapters in ffmpeg's metadata file format."""
    def esc(text):
        for ch in "\\=;#\n":
            text = text.replace(ch, "\\" + ch)
        return text
    lines = [";FFMETADATA1"] + [f"{k}={esc(v)}" for k, v in tags.items()]
    for a, b, title in chapters:
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={round(a * 1000)}",
                  f"END={round(b * 1000)}", f"title={esc(title)}"]
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def video_packets(path, t0, t1):
    """Video packets between t0-3 and t1+3 as (pts, dts, is_key) tuples sorted by pts.
    dts is None where ffprobe gives N/A (the first packet of a stream or window in some
    containers, such as Matroska); packets without a pts are skipped."""
    out = _run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "packet=pts_time,dts_time,flags", "-of", "csv=p=0",
                "-read_intervals", f"{max(t0 - 3, 0):.3f}%{t1 + 3:.3f}", str(path)])
    pkts = []
    for line in out.splitlines():
        parts = line.strip().split(",")
        if len(parts) >= 3 and parts[0] not in ("", "N/A"):
            dts = float(parts[1]) if parts[1] not in ("", "N/A") else None
            pkts.append((float(parts[0]), dts, "K" in parts[2]))
    return sorted(pkts, key=lambda p: p[0])


# audio codecs that can go through the MPEG-TS pieces and into an MP4 as they are;
# anything else (DTS, FLAC, ...) is converted to AAC when the pieces are cut
COPY_AUDIO = {"aac", "ac3", "eac3", "mp3", "mp2", "opus"}
COPY_AUDIO_MKV = COPY_AUDIO | {"dts"}          # (an MP4 can't hold DTS)
# video codecs that can be cut by copying (through MPEG-TS pieces); others are re-encoded
COPY_BSF = {"h264": "h264_mp4toannexb", "hevc": "hevc_mp4toannexb"}


def audio_streams(path):
    """[(codec_name, channels)] for the audio streams, in file order."""
    data = json.loads(_run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
                            "stream=codec_name,channels", "-of", "json", str(path)]))
    return [(s.get("codec_name", ""), int(s.get("channels") or 2))
            for s in data.get("streams", [])]


def audio_args(streams, log=None, fmt="mp4"):
    """ffmpeg options for the audio streams: copy what can be copied, convert the rest to
    AAC. Returns (cut_args, final_codecs): options for cutting the pieces, and the codec each
    stream has afterwards. An MKV can keep DTS as it is."""
    args, final = [], []
    copyable = COPY_AUDIO_MKV if fmt == "mkv" else COPY_AUDIO
    for k, (codec, channels) in enumerate(streams):
        if codec in copyable:
            final.append(codec)
            continue
        if log:
            log(f"    note: audio track {k + 1} is {codec or 'unknown'}, which can't be "
                f"copied into the {fmt.upper()}; converting it to AAC")
        args += [f"-c:a:{k}", "aac", f"-b:a:{k}", f"{min(640, 96 * channels)}k"]
        final.append("aac")
    return args, final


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
    keys = [p for p in video_packets(path, e - 10, e)
            if p[2] and p[1] is not None and p[0] <= e + 0.02]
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


# ---------------------------------------------------------------- checking the marks

SEAM_WINDOW = 30.0        # seconds looked at on each side of a mark
SEAM_TOLERANCE = 2.0      # a mark this close to a black, silent stretch is confirmed


def find_seams(path, t0, t1):
    """Stretches between t0 and t1 where the picture is black and the sound is silent at the
    same time, as (start, end) times in the file. Broadcast recordings have one at each
    seam between a film and its ads. (A file with no sound is judged by black frames alone.)"""
    t0 = max(t0, 0.0)
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-v", "info", "-ss", f"{t0:.3f}",
           "-t", f"{t1 - t0:.3f}", "-i", str(path),
           "-vf", "scale=320:180,blackdetect=d=0.04:pix_th=0.12"]
    has_audio = bool(audio_streams(path))
    if has_audio:
        cmd += ["-af", "silencedetect=n=-45dB:d=0.12"]
    log = _run(cmd + ["-f", "null", "-"], want_stderr=True).replace("\r", "\n")
    black = [(float(a) + t0, float(b) + t0) for a, b in
             re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", log)]
    if not has_audio:
        return black
    silent, start = [], None
    for line in log.splitlines():
        m = re.search(r"silence_start: (-?[\d.]+)", line)
        if m:
            start = max(float(m.group(1)), 0.0)
        m = re.search(r"silence_end: ([\d.]+)", line)
        if m and start is not None:
            silent.append((start + t0, float(m.group(1)) + t0))
            start = None
    seams = []
    for bs, be in black:
        for ss, se in silent:
            if ss <= be + 1 and se >= bs - 1:
                seams.append((min(bs, ss), max(be, se)))
                break
    return seams


def parse_time(text):
    """Seconds from "83.5", "1:23.5" or "1:02:03.5". Raises ValueError."""
    parts = text.strip().split(":")
    if not 1 <= len(parts) <= 3 or not all(parts):
        raise ValueError(f"not a time: {text!r}")
    total = 0.0
    for part in parts:
        value = float(part)
        if value < 0 or value != value or value == float("inf"):
            raise ValueError(f"not a time: {text!r}")
        total = total * 60 + value
    return total


def format_time(t):
    """h:mm:ss.s for a time in seconds."""
    t = max(t, 0.0)
    tenths = int(round(t * 10))
    h, rest = divmod(tenths, 36000)
    m, rest = divmod(rest, 600)
    return f"{h}:{m:02d}:{rest // 10:02d}.{rest % 10}"


def ad_spans(chapters, is_ad):
    """The ad chapters as [start, end] pairs, adjacent ones joined."""
    spans = []
    for s, e, title in sorted(chapters):
        if is_ad(title):
            if spans and s - spans[-1][1] < 0.05:
                spans[-1][1] = max(e, spans[-1][1])
            else:
                spans.append([s, e])
    return spans


MARKED_AD = "Advertisement (marked)"        # title given to the spans in Options.marks


def clean_marks(marks, duration):
    """The ad spans as sorted, non-overlapping [start, end] pairs inside the file."""
    spans = sorted((max(float(a), 0.0), min(float(b), duration)) for a, b in marks)
    out = []
    for a, b in spans:
        if b - a < 0.05:
            continue
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def apply_marks(chapters, marks, duration):
    """The chapter list with the given ad spans (titled MARKED_AD) cut out of the file's
    own chapters. The file's own ad chapters count for nothing then: one outside the spans
    is kept like the rest. A file without chapters becomes one untitled chapter cut by the
    spans."""
    spans = clean_marks(marks, duration)
    out = []
    for s, e, title in (chapters or [(0.0, duration, "")]):
        for a, b in spans:
            if b <= s or a >= e:
                continue
            if a > s:
                out.append((s, a, title))
            s = max(s, b)
            if s >= e:
                break
        if e - s > 0.001:
            out.append((s, e, title))
    out += [(a, b, MARKED_AD) for a, b in spans]
    return sorted(out, key=lambda c: (c[0], c[1]))


# ---------------------------------------------------------------- ads seen before

FP_HOP = 0.1238            # seconds between audio fingerprint items
ADS_LIBRARY = Path.home() / ".video_cleanup_ads.json"
MIN_MATCH = 40             # items (about 5 s) that must agree to call something a repeat
MIN_KNOWN = 8.0            # seconds: a repeat on its own shorter than this is not proposed


def audio_fingerprint(path, stop=None):
    """The Chromaprint fingerprint of a file's sound: one 32-bit number about every
    0.12 s, the same for the same sound even when it has been re-encoded or is quieter.
    Takes a few seconds for a film (the sound only is read)."""
    cmd = [find_tool("ffmpeg") or "ffmpeg", "-hide_banner", "-v", "error", "-nostdin",
           "-i", str(path), "-vn", "-ac", "1", "-f", "chromaprint", "-fp_format", "raw", "-"]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          stdin=subprocess.DEVNULL, **_NO_WINDOW) as p:
        _watch(p)
        out, err = p.communicate()
    _check_cancel()
    if stop is not None and stop.is_set():
        raise Cancelled()
    if p.returncode:
        raise ProcessingError("ffmpeg failed: " + err.decode("utf-8", "replace").strip()[-600:])
    return list(struct.unpack(f"<{len(out) // 4}I", out[:len(out) // 4 * 4]))


def load_ads(path=None):
    """The ads remembered so far: a list of {"fp": [ints], "seconds", "added", "seen"}.
    A missing or damaged file is an empty library."""
    try:
        data = json.loads(Path(path or ADS_LIBRARY).read_text(encoding="utf-8"))
        out = []
        for e in data["ads"]:
            raw = base64.b64decode(e["fp"], validate=True)
            if len(raw) < 4 or float(e["seconds"]) <= 0:
                continue
            out.append({"fp": list(struct.unpack(f"<{len(raw) // 4}I", raw[:len(raw) // 4 * 4])),
                        "seconds": float(e["seconds"]), "added": str(e.get("added", "")),
                        "seen": int(e.get("seen", 1))})
        return out
    except (OSError, ValueError, KeyError, TypeError, binascii.Error, struct.error):
        return []


def save_ads(entries, path=None):
    path = Path(path or ADS_LIBRARY)
    data = {"version": 1, "ads": [
        {"fp": base64.b64encode(struct.pack(f"<{len(e['fp'])}I", *e["fp"])).decode("ascii"),
         "seconds": round(e["seconds"], 1), "added": e["added"], "seen": e["seen"]}
        for e in entries]}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)                  # never leave a half-written library


def match_ads(entries, query, min_run=MIN_MATCH, limit=50):
    """Where the fingerprint `query` contains sound that one of the remembered ads has.
    Returns [(start item, end item, entry index)] (item numbers in the query). The sound
    must agree for min_run items in a row (a few mismatches are forgiven)."""
    index = {}
    for k, e in enumerate(entries):
        for j, value in enumerate(e["fp"]):
            index.setdefault(value, []).append((k, j))
    votes = {}
    for i, value in enumerate(query):
        hits = index.get(value, ())
        if len(hits) > limit:              # silence and other values everything has
            continue
        for k, j in hits:
            votes[(k, i - j)] = votes.get((k, i - j), 0) + 1
    found = []
    for (k, off), count in sorted(votes.items(), key=lambda kv: -kv[1]):
        if count < 6:
            break
        lib = entries[k]["fp"]
        start = last = None
        miss = 0
        for i in range(max(0, off), min(len(query), len(lib) + off)):
            if (query[i] ^ lib[i - off]).bit_count() <= 10:
                if start is None:
                    start = i
                last, miss = i, 0
            elif start is not None:
                miss += 1
                if miss > 3:
                    if last - start + 1 >= min_run:
                        found.append((start, last + 1, k))
                    start = None
        if start is not None and last - start + 1 >= min_run:
            found.append((start, last + 1, k))
    return sorted(found)


def merge_spans(spans, gap=2.0):
    """[start, end] pairs sorted, with the ones that overlap or lie within gap seconds joined."""
    out = []
    for a, b in sorted([float(x), float(y)] for x, y in spans):
        if out and a <= out[-1][1] + gap:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def find_known(path, entries=None, stop=None):
    """The stretches of the file whose sound is an ad remembered before, as [start, end]
    seconds. [] when nothing is remembered (and then the file is not even read)."""
    entries = load_ads() if entries is None else entries
    if not entries:
        return []
    fp = audio_fingerprint(path, stop)
    # an item is a match when its window overlaps the ad, so a matched stretch starts up to
    # two seconds early: trim it so that it never reaches into the film
    spans = [[a * FP_HOP + 2.0, b * FP_HOP - 0.5] for a, b, _k in match_ads(entries, fp)]
    return [[round(a, 2), round(b, 2)] for a, b in merge_spans(spans) if b - a >= 3]


def learn_ads(path, spans, library=None, stop=None):
    """Remember the sound of these stretches of the file (the ads that were cut) so they
    can be recognised in other files. A stretch that is mostly in the library already only
    counts as seen again. Returns (added, seen again)."""
    path_lib = library or ADS_LIBRARY
    entries = load_ads(path_lib)
    fp = audio_fingerprint(path, stop)
    added = again = 0
    for a, b in merge_spans(spans, gap=0.5):
        chunk = fp[int(a / FP_HOP):int(b / FP_HOP)]
        if len(chunk) < MIN_MATCH:
            continue
        covered = set()
        hit = set()
        for s, e, k in match_ads(entries, chunk):
            covered.update(range(s, e))
            hit.add(k)
        if len(covered) >= 0.7 * len(chunk):
            for k in hit:
                entries[k]["seen"] += 1
            again += 1
        else:
            entries.append({"fp": chunk, "seconds": len(chunk) * FP_HOP,
                            "added": time.strftime("%Y-%m-%d"), "seen": 1})
            added += 1
    if added or again:
        save_ads(entries, path_lib)
    return added, again


def combine_breaks(found, known):
    """The breaks plus the stretches known to be ads: a break that a known ad overlaps
    grows to cover it; a known ad outside every break (at least MIN_KNOWN long) becomes one."""
    out = [list(map(float, b)) for b in found]
    for ka, kb in merge_spans(known):
        hit = [b for b in out if b[0] < kb and ka < b[1]]
        if hit:
            hit[0][0], hit[0][1] = min(hit[0][0], ka), max(hit[0][1], kb)
        elif kb - ka >= MIN_KNOWN:
            out.append([ka, kb])
    return [[round(a, 2), round(b, 2)] for a, b in merge_spans(out, gap=0.0)]


# ---------------------------------------------------------------- finding ad breaks

SCENE_CUT = 0.25          # frame-to-frame change (0-1) counted as a cut in the picture
MIN_BREAK, MAX_BREAK = 15.0, 420.0      # seconds: shorter or longer stretches are not breaks


def scan_file(path, duration, progress=None, stop=None):
    """One pass over the whole file (several minutes for a film: it decodes every frame, at
    about 20 times real time for 720p). Returns (seams, cuts): the black and silent
    stretches as (start, end), and the times of the cuts in the picture. progress(fraction)
    is called as it goes; set the stop event to give up (raises Cancelled)."""
    has_audio = bool(audio_streams(path))
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpname:
        tmp = Path(tmpname)
        vf = ("scale=320:180,blackdetect=d=0.04:pix_th=0.12,scale=160:90,"
              f"select='gt(scene,{SCENE_CUT})',"
              "metadata=print:key=lavfi.scene_score:file=scenes.txt")
        cmd = [find_tool("ffmpeg") or "ffmpeg", "-hide_banner", "-nostdin", "-nostats",
               "-v", "info", "-y", "-progress", "pipe:1", "-i", str(Path(path).absolute()),
               "-vf", vf]
        if has_audio:
            cmd += ["-af", "silencedetect=n=-45dB:d=0.12"]
        cmd += ["-f", "null", "-"]
        with open(tmp / "log.txt", "w", encoding="utf-8") as logfile:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=logfile, text=True,
                                 encoding="utf-8", errors="replace",
                                 stdin=subprocess.DEVNULL, cwd=tmp, **_NO_WINDOW)
            _watch(p)
            for line in p.stdout:
                if stop is not None and stop.is_set():
                    p.kill()
                    p.wait()
                    p.stdout.close()
                    raise Cancelled()
                key, _, value = line.strip().partition("=")
                if key == "out_time_us" and progress and duration > 0:
                    try:
                        progress(min(int(value) / 1e6 / duration, 1.0))
                    except ValueError:
                        pass
            code = p.wait()
            p.stdout.close()
        _check_cancel()
        if progress and not code:
            progress(1.0)
        log = (tmp / "log.txt").read_text(encoding="utf-8", errors="replace").replace("\r", "\n")
        if code:
            raise ProcessingError("ffmpeg failed: " + log.strip()[-600:])
        scenes = tmp / "scenes.txt"
        cuts = [float(m.group(1)) for m in re.finditer(
            r"pts_time:([\d.]+)", scenes.read_text(errors="replace") if scenes.exists() else "")]
    black = [(float(a), float(b)) for a, b in
             re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", log)]
    if not has_audio:
        return black, cuts
    silent, start = [], None
    for line in log.splitlines():
        m = re.search(r"silence_start: (-?[\d.]+)", line)
        if m:
            start = max(float(m.group(1)), 0.0)
        m = re.search(r"silence_end: ([\d.]+)", line)
        if m and start is not None:
            silent.append((start, float(m.group(1))))
            start = None
    seams = []
    for bs, be in black:
        for ss, se in silent:
            if ss <= be + 1 and se >= bs - 1:
                seams.append((min(bs, ss), max(be, se)))
                break
    return seams, cuts


def find_breaks(seams, cuts, duration, gap_fill=45.0):
    """Likely ad breaks as [start, end] pairs. The file is cut into stretches at the middle
    of every black, silent seam; a stretch whose picture cuts much faster than the file's
    usual rate (ads change shot every second or two, films every ten or so) is ad-like;
    neighbouring ad-like stretches are joined, and a short ordinary stretch between two is
    taken in. Stretches that come out shorter than MIN_BREAK or longer than MAX_BREAK are
    dropped (the file's start and end are exempt: a pre-roll can be short)."""
    if duration <= 0:
        return []
    bounds = [0.0] + sorted((a + b) / 2 for a, b in seams) + [duration]
    bounds = [b for i, b in enumerate(bounds) if i == 0 or b - bounds[i - 1] > 0.5]
    if bounds[-1] != duration:
        bounds.append(duration)
    segs = [(bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1)]

    def rate(a, b):                                  # cuts per 10 s
        return sum(1 for c in cuts if a <= c < b) / max(b - a, 1.0) * 10

    windows = sorted(rate(t, t + 60) for t in range(0, max(int(duration) - 60, 1), 30))
    usual = windows[len(windows) // 2] if windows else 0.0
    threshold = max(3.5, 2.5 * usual)
    flags = [rate(a, b) >= threshold for a, b in segs]
    for i in range(1, len(segs) - 1):
        if not flags[i] and flags[i - 1] and flags[i + 1] and segs[i][1] - segs[i][0] < gap_fill:
            flags[i] = True
    out = []
    for (a, b), ad in zip(segs, flags):
        if ad:
            if out and abs(out[-1][1] - a) < 0.01:
                out[-1][1] = b
            else:
                out.append([a, b])
    return [[round(a, 2), round(b, 2)] for a, b in out
            if MIN_BREAK <= b - a <= MAX_BREAK
            or (a < 1 and b - a >= 3) or (b > duration - 1 and b - a >= MIN_BREAK)]


def detect_breaks(path, duration, progress=None, stop=None):
    """Scan the file and return the likely ad breaks (see find_breaks)."""
    seams, cuts = scan_file(path, duration, progress, stop)
    return find_breaks(seams, cuts, duration)


def check_marks(path, chapters, is_ad, duration, window=SEAM_WINDOW, tolerance=SEAM_TOLERANCE):
    """Look at the picture and sound around each place where an ad starts or ends and say
    whether a seam is there. One dict per mark: time, kind ("start" or "end" of the ad),
    state ("ok": a seam within tolerance seconds; "off": a seam in the window but not
    that close; "none": no seam to judge by) and seam ((start, end) of the nearest one)."""
    spans = ad_spans(chapters, is_ad)
    marks = [(s, "start") for s, _ in spans if s > 0.5] + \
            [(e, "end") for _, e in spans if e < duration - 0.5]
    marks.sort()
    windows = []
    for t, _ in marks:
        lo, hi = max(t - window, 0.0), min(t + window, duration)
        if windows and lo <= windows[-1][1]:
            windows[-1][1] = hi
        else:
            windows.append([lo, hi])
    seams = []
    for lo, hi in windows:
        seams += find_seams(path, lo, hi)
    out = []
    for t, kind in marks:
        near = [x for x in seams if x[0] - window <= t <= x[1] + window]
        best = min(near, key=lambda x: 0 if x[0] <= t <= x[1] else min(abs(x[0] - t), abs(x[1] - t)),
                   default=None)
        gap = 0.0 if best is None else (0.0 if best[0] <= t <= best[1]
                                        else min(abs(best[0] - t), abs(best[1] - t)))
        state = "none" if best is None else "ok" if gap <= tolerance else "off"
        out.append({"time": t, "kind": kind, "state": state, "seam": best})
    return out


def marks_summary(result):
    """(level, short text) for a check_marks result. Levels: "none" (no ad marks),
    "ok", "check" (a mark has a seam elsewhere: it may cut film or leave ad) and
    "unverified" (no seam anywhere near the marks, so the picture says nothing; common in
    streaming files, where ads are joined without a black, silent gap)."""
    if not result:
        return "none", "no ad marks"
    off = sum(1 for m in result if m["state"] == "off")
    ok = sum(1 for m in result if m["state"] == "ok")
    if off:
        return "check", f"check {off} of {len(result)} mark{'s' if len(result) != 1 else ''}"
    if ok:
        return "ok", "marks confirmed" if ok == len(result) else \
            f"{ok} of {len(result)} marks confirmed"
    return "unverified", "can't verify the marks"


def describe_mark(m):
    """One line about a mark, for the report and the job window."""
    what = "ad starts" if m["kind"] == "start" else "ad ends"
    at = f"{format_duration(m['time'])} ({m['time']:.1f} s)"
    if m["state"] == "ok":
        return f"{at}  {what}: confirmed (black, silent seam here)"
    if m["state"] == "none":
        return f"{at}  {what}: no black, silent seam nearby to check against"
    mid = (m["seam"][0] + m["seam"][1]) / 2
    return (f"{at}  {what}: the seam is {mid - m['time']:+.1f} s from this mark, "
            f"at {mid:.1f} s; the cut may remove film or leave some ad")


def clean_output_name(text):
    """The output file name (without extension) for what the user typed: "" for none, else
    the name with a trailing .mp4 or .mkv removed. Raises ValueError, with a message fit to show,
    if it can't be a file name."""
    name = text.strip()
    if name.lower().endswith((".mp4", ".mkv")):
        name = name[:-4]
    name = name.strip().rstrip(". ")
    if not name:
        if text.strip():
            raise ValueError("That is not a usable file name.")
        return ""
    bad = sorted({c for c in name if c in '/\\:*?"<>|' or ord(c) < 32})
    if bad:
        shown = " ".join(c if ord(c) >= 32 else "(control character)" for c in bad)
        raise ValueError(f"A file name can't contain: {shown}")
    if len(name) > 200:
        raise ValueError("That name is too long (200 characters at most).")
    return name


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

SUB_FLAGS = ("default", "forced", "hearing_impaired")   # kept on each subtitle track
_GENERIC_HANDLER = re.compile(r"^(subtitle|sub|text|sbtl)\w*$", re.I)   # not a real name


def subtitle_streams(path):
    """All subtitle streams of the file, as dicts: index, codec, language, title and the
    flags in SUB_FLAGS. The title is the track name; an MP4 keeps it as the handler name,
    unless that is only the generic one ffmpeg writes."""
    data = json.loads(_run(
        ["ffprobe", "-v", "error", "-select_streams", "s", "-show_entries",
         "stream=index,codec_name:stream_tags=language,title,handler_name"
         ":stream_disposition=" + ",".join(SUB_FLAGS), "-of", "json", str(path)]))
    out = []
    for s in data.get("streams", []):
        tags, disp = s.get("tags", {}), s.get("disposition", {})
        title = (tags.get("title") or "").strip()
        handler = (tags.get("handler_name") or "").strip()
        if not title and handler and not _GENERIC_HANDLER.match(handler.replace(" ", "")):
            title = handler
        out.append({"index": s["index"], "codec": s.get("codec_name", ""),
                    "lang": tags.get("language", "und"), "title": title,
                    "flags": [f for f in SUB_FLAGS if disp.get(f)]})
    return out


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


PICTURE_SUBS = {"dvd_subtitle": "S_VOBSUB", "hdmv_pgs_subtitle": "S_HDMV/PGS"}


def parse_hexdump(text):
    """The bytes of an ffprobe -show_data dump ("00000000: 5047 ...  PG...")."""
    out = bytearray()
    for line in text.split("\n"):
        if len(line) > 10 and line[8:10] == ": ":
            out += bytes.fromhex(line[10:50].replace(" ", ""))
    return bytes(out)


def read_picture_subs(src, indexes):
    """{stream index: (codec private data, [(pts, duration or None, data)])} for the picture
    subtitle streams `indexes`, read in one pass over the file."""
    data = json.loads(_run(
        ["ffprobe", "-v", "error", "-select_streams", "s", "-show_data", "-show_entries",
         "stream=index,extradata:packet=stream_index,pts_time,duration_time,size,data",
         "-of", "json", str(src)]))
    private = {s["index"]: parse_hexdump(s.get("extradata", ""))
               for s in data.get("streams", []) if s["index"] in indexes}
    packets = {i: [] for i in indexes}
    for pkt in data.get("packets", []):
        i = pkt.get("stream_index")
        if i not in packets or pkt.get("pts_time") in (None, "N/A"):
            continue
        raw = parse_hexdump(pkt.get("data", ""))
        if len(raw) != int(pkt.get("size", -1)):
            raise ProcessingError(f"could not read the subtitle packets of track {i}")
        dur = pkt.get("duration_time")
        dur = float(dur) if dur not in (None, "N/A") and float(dur) < 86400 else None
        packets[i].append((float(pkt["pts_time"]), dur, raw))
    return {i: (private.get(i, b""), sorted(packets[i], key=lambda p: p[0])) for i in indexes}


def pgs_info(data):
    """(shows something, can be shown on its own, state byte) for one PGS display set (a
    Matroska block: segments of type, 2-byte size, payload)."""
    i, kinds, state, objects = 0, [], 0, 0
    while i + 3 <= len(data):
        kind, size = data[i], int.from_bytes(data[i + 1:i + 3], "big")
        payload = data[i + 3:i + 3 + size]
        kinds.append(kind)
        if kind == 0x16 and len(payload) >= 11:          # presentation composition segment
            state, objects = payload[7], payload[10]
        i += 3 + size
    return objects > 0, objects > 0 and 0x15 in kinds and state in (0x40, 0x80), state


def pgs_restate(data, state):
    """The display set with the composition state of its first segment changed."""
    if data[0] != 0x16 or len(data) < 10:
        return data
    return data[:3 + 7] + bytes([state]) + data[3 + 8:]


def pgs_clear(like, number):
    """A display set that clears the screen, made to match the picture size of `like`."""
    size = like[3:3 + 5] if len(like) >= 8 and like[0] == 0x16 else b"\x07\x80\x04\x38\x10"
    payload = size + number.to_bytes(2, "big") + bytes([0x00, 0x00, 0x00, 0x00])
    return bytes([0x16]) + len(payload).to_bytes(2, "big") + payload + bytes([0x80, 0, 0])


def cut_picture_packets(packets, ranges, codec, base=0.0):
    """Keep the picture-subtitle packets inside the kept ranges and move them to where that
    part of the video ends up (plus `base` seconds). Returns [(time, duration, data)].
    For PGS, a caption on screen when a range begins is shown again at its start, and one
    still on screen when a range ends is cleared there, so no caption is lost or left behind."""
    pgs = codec == "hdmv_pgs_subtitle"
    out, where, number = [], 0.0, 0
    for s, e in ranges:
        shown = None                      # the display set on screen at s (PGS)
        for pts, dur, data in packets:
            if pts >= s:
                break
            if pgs:
                on, alone, state = pgs_info(data)
                shown = (pts, dur, data, state) if on and alone else None
        visible = False
        if shown:
            out.append((where + base, None, pgs_restate(shown[2], 0x80)))
            visible = True
        for pts, dur, data in packets:
            if pts < s - 1e-9 or pts >= e - 1e-9:
                continue
            if pgs:
                visible = pgs_info(data)[0]
            elif dur is not None:
                dur = max(0.0, min(dur, e - pts))
            out.append((where + (pts - s) + base, dur, data))
        if pgs and visible:
            number += 1
            like = out[-1][2]
            out.append((where + (e - s) + base, None, pgs_clear(like, number)))
        where += e - s
    return out


def _vint(n):
    for length in range(1, 9):
        if n < (1 << (7 * length)) - 1:
            return (n | (1 << (7 * length))).to_bytes(length, "big")
    raise ValueError("too large")


def _el(ident, payload):
    return ident + _vint(len(payload)) + payload


def _uint(n):
    return n.to_bytes(max(1, (n.bit_length() + 7) // 8), "big")


def write_picture_mkv(path, codec, private, packets, language="und"):
    """Write one picture-subtitle track as a small Matroska file, for ffmpeg to copy from.
    packets: [(seconds, duration or None, data)] in time order."""
    entry = (_el(b"\xD7", _uint(1)) + _el(b"\x73\xC5", _uint(1)) + _el(b"\x83", _uint(17))
             + _el(b"\x86", PICTURE_SUBS[codec].encode()) + _el(b"\x9C", _uint(0))
             + _el(b"\x22\xB5\x9C", (language or "und").encode()))
    if private:
        entry += _el(b"\x63\xA2", private)
    header = _el(b"\x1A\x45\xDF\xA3", _el(b"\x42\x86", _uint(1)) + _el(b"\x42\xF7", _uint(1))
                 + _el(b"\x42\xF2", _uint(4)) + _el(b"\x42\xF3", _uint(8))
                 + _el(b"\x42\x82", b"matroska") + _el(b"\x42\x87", _uint(4))
                 + _el(b"\x42\x85", _uint(2)))
    body = (_el(b"\x15\x49\xA9\x66", _el(b"\x2A\xD7\xB1", _uint(1000000))
                + _el(b"\x4D\x80", b"video-cleanup") + _el(b"\x57\x41", b"video-cleanup"))
            + _el(b"\x16\x54\xAE\x6B", _el(b"\xAE", entry)))
    clusters = []
    for t, dur, data in packets:
        ms = max(0, round(t * 1000))
        block = _el(b"\xA1", b"\x81\x00\x00\x00" + data)
        if dur:
            block += _el(b"\x9B", _uint(max(1, round(dur * 1000))))
        clusters.append(_el(b"\x1F\x43\xB6\x75", _el(b"\xE7", _uint(ms)) + _el(b"\xA0", block)))
    Path(path).write_bytes(header + _el(b"\x18\x53\x80\x67", body + b"".join(clusters)))


def build_subtitles(src, ranges, tmp, log, fmt="mp4"):
    """Re-time each subtitle track the output format can hold; returns [(kind, path, track)]
    in the source's order, where kind is "text" (an SRT file) or "picture" (a small MKV) and
    track is the subtitle_streams entry (language, title, flags). Picture tracks (DVD,
    Blu-ray) need an MKV output; for an MP4 they are named in the log."""
    subs = []
    streams = subtitle_streams(src)
    wanted = []
    for t in streams:
        if t["codec"] in TEXT_SUB_CODECS:
            wanted.append(t)
        elif t["codec"] in PICTURE_SUBS and fmt == "mkv":
            wanted.append(t)
        elif t["codec"] in PICTURE_SUBS:
            log(f"    note: subtitle track {t['index']} ({t['lang']}) is picture-based "
                f"({t['codec']}) and can't be carried into an MP4; choose MKV output to keep it")
        else:
            log(f"    note: subtitle track {t['index']} ({t['lang']}) is picture-based "
                f"({t['codec'] or 'unknown'}) and can't be carried over")
    pictures = {t["index"] for t in wanted if t["codec"] in PICTURE_SUBS}
    picture_data = {}
    if pictures:
        log("    reading the picture subtitles (this reads the whole file once) ...")
        try:
            picture_data = read_picture_subs(src, pictures)
        except ProcessingError as e:
            log(f"    warning: could not read the picture subtitles: {e}")
    for track in wanted:
        idx, lang = track["index"], track["lang"]
        name = f" \"{track['title']}\"" if track["title"] else ""
        flags = f" [{', '.join(track['flags'])}]" if track["flags"] else ""
        if idx in pictures:
            if idx not in picture_data:
                continue
            private, packets = picture_data[idx]
            cut = cut_picture_packets(packets, ranges, track["codec"], BASE)
            out = tmp / f"sub{idx}.mkv"
            write_picture_mkv(out, track["codec"], private, cut, lang)
            subs.append(("picture", out, track))
            log(f"    subtitles ({lang}){name}{flags}: {len(cut)} picture(s) kept "
                f"({track['codec']})")
            continue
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
        subs.append(("text", out, track))
        log(f"    subtitles ({lang}){name}{flags}: {len(cues)} cue(s) kept")
    return subs


# ---------------------------------------------------------------- cutting

def build_tracks(src, ranges, tmp, exact, vinfo, content_end, log, vf=None,
                 progress=None, whole=False, quality=None, codec="h264", preset=None,
                 hw="", fmt="mp4"):
    """Cut the kept ranges into a video track and an audio track (lists of MPEG-TS
    pieces whose timestamps are the originals minus the ad time removed before them).
    With whole=True (or a vf filter chain, such as crop/scale) every kept range is
    re-encoded in one pass, cut exactly, as H.264 or (codec="h265") H.265;
    progress(fraction) is then called as it goes. quality is the CRF and preset the encoder
    speed (automatic: see default_crf; medium for a whole video, slow for the short
    stretches next to cuts). Returns (video, audio pieces)."""
    whole = whole or bool(vf)
    if codec == "h265" and not whole:
        raise ProcessingError("H.265 needs the whole video to be re-encoded")
    if exact and not whole and vinfo.get("codec_name") != "h264":
        log(f"    warning: video is {vinfo.get('codec_name')}, not h264; "
            "cutting on keyframes instead")
        exact = False

    vsegs, asegs = [], []
    a_streams = audio_streams(src)
    a_cut_args, _ = audio_args(a_streams, log, fmt)        # (logs the conversions once)
    removed = 0.0     # ad time removed before the current range

    def common(start, length):
        return ["-ss", f"{start:.6f}", "-t", f"{length:.6f}"]

    def stamps():
        return ["-copypriorss", "0", "-copyts", "-output_ts_offset", f"{BASE - removed:.6f}",
                "-muxdelay", "0", "-muxpreload", "0"]

    def video_copy(start, length):
        f = tmp / f"v{len(vsegs):03d}.ts"
        run_ffmpeg(*common(start, length), "-i", str(src), "-map", "0:v:0", "-an",
                   "-c:v", "copy", *(["-bsf:v", COPY_BSF[vinfo["codec_name"]]]
                                     if vinfo.get("codec_name") in COPY_BSF else []),
                   *stamps(), str(f))
        vsegs.append(f)

    # short stretches next to cuts: slow preset, very high quality (they are tiny);
    # a whole video: medium preset, CRF 18 (visually near-lossless, much faster)
    enc, crf, speed = encoder_args(vinfo, whole, quality, codec, preset, keep_profile=True,
                                   hw=hw)
    enc += ["-fps_mode", "passthrough"]
    hevc = codec == "h265"

    total = sum(e - s for s, e in ranges) or 1.0
    done = 0.0                                   # seconds of kept video encoded so far

    def video_encode(start, length, vf=None):
        # ffmpeg counts -t from the first frame it keeps, which is the first one at or after
        # `start`, not `start` itself: measure from that frame so that the stretch ends
        # before start+length and does not take in the frame that begins the next piece
        first = [p[0] for p in video_packets(src, start, start + 1) if p[0] >= start - 1e-4]
        if first:
            length = max(start + length - min(first), 0.001)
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
        if not a_streams:                       # a video without sound has no audio pieces
            return
        f = tmp / f"a{len(asegs):03d}.ts"
        run_ffmpeg(*common(s, e - s), "-i", str(src), "-map", "0:a?", "-vn",
                   "-c:a", "copy", *a_cut_args, *stamps(), str(f))
        asegs.append(f)

    prev_end = 0.0
    for s, e in ranges:
        removed += s - prev_end
        prev_end = e
        audio_copy(s, e)                        # audio is cut by its own timestamps

        if whole:                               # re-encoding everything, so the cut is
            log(f"    re-encoding {s:.1f} -> {e:.1f} ({e - s:.0f}s)"   # exact here too
                f" as {'H.265' if hevc else 'H.264'}, CRF {crf}, preset {speed}"
                f"{' (NVIDIA NVENC)' if hw and whole else ''} ...")
            video_encode(s, e - s, vf)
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
    is_ad = (lambda title: bool(rx.search(title))) if opts.remove_ads else (lambda title: False)
    chapters, duration = get_chapters(src)
    had_chapters = bool(chapters)
    if opts.marks is not None and opts.remove_ads:
        chapters = apply_marks(chapters, opts.marks, duration)
        is_ad = lambda title: title == MARKED_AD            # noqa: E731
    ads = [(s, e, t) for s, e, t in chapters if is_ad(t)]
    if not ads and not opts.skip_start and not opts.skip_end and not opts.transforms:
        reason = ("no ads marked" if opts.marks is not None else "no advertisement chapters"
                  ) if opts.remove_ads else "nothing to do"
        log(f"{src.name}: {reason}, skipping")
        return "skipped", reason
    vinfo = probe_video(src)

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

    if opts.auto_crop:                  # look at the kept parts of the picture
        if opts.crop_active:
            log("    note: automatic crop replaces the crop sizes you gave")
        noted = []
        found = detect_crop(src, vinfo, ranges, log=lambda m: (
            noted.append(m), log("    automatic crop: " + m)))
        opts = replace(opts, auto_crop=False, crop_left=found[0], crop_right=found[1],
                       crop_top=found[2], crop_bottom=found[3])
        if not noted:
            log("    automatic crop: " + (f"left {found[0]}, right {found[1]}, top {found[2]}, "
                                          f"bottom {found[3]}" if any(found)
                                          else "no unchanging borders found"))
    filters, size = [], (int(vinfo["width"]), int(vinfo["height"]))
    crop_vf = None
    if opts.crop_active:
        crop_vf, size = crop_filter(opts, vinfo, log)
        filters.append(crop_vf)
    if opts.max_height > 0:
        if size[1] > opts.max_height:
            filters.append(scale_filter(opts.max_height))
        else:
            log(f"    note: the picture is already {size[1]} high, not scaling to "
                f"{opts.max_height}")
    if len(filters) > (1 if crop_vf else 0):         # a scale filter was added
        size = (round(size[0] * opts.max_height / size[1] / 2) * 2, opts.max_height)
    vf = ",".join(filters) or None
    whole = opts.reencode or opts.codec == "h265" or bool(vf)     # re-encode everything
    hw = ""                                                       # NVENC, when used
    if not ads and not opts.skip_start and not opts.skip_end and not whole:
        log(f"{src.name}: nothing to do, skipping")
        return "skipped", "nothing to do"
    if not whole and vinfo.get("codec_name") not in COPY_BSF:
        log(f"    note: the video is {vinfo.get('codec_name', 'unknown')}, which can't be cut "
            "by copying; re-encoding the whole video")
        whole = True
    if whole and not opts.exact:
        log("    note: the whole video is re-encoded, and its cuts are exact (keyframe cuts "
            "are not used)")

    removed = content_end - sum(e - s for s, e in ranges)
    log(f"{src.name}: " + (f"{len(ads)} ad chapter(s)" if opts.remove_ads else "keeping ads")
        + (f", start cut at keyframe {lo:.3f}s" if opts.skip_start else "")
        + (f", end cut at keyframe {hi:.3f}s" if opts.skip_end else "")
        + f"; removing {removed:.1f}s, keeping {len(ranges)} segment(s)")
    if vf:
        log(f"    picture: {vinfo['width']}x{vinfo['height']} -> "
            f"{size[0]}x{size[1]}  ({vf})")
    if whole:
        crf = opts.quality if opts.quality is not None else default_crf(True, opts.codec)
        hw = pick_hardware(opts.hardware, opts.codec, vinfo.get("pix_fmt", "yuv420p"), log)
        log(f"    the whole video will be re-encoded as "
            f"{'H.265' if opts.codec == 'h265' else 'H.264'} (CRF {crf}, preset "
            f"{opts.preset or 'medium'}{', NVIDIA NVENC' if hw else ''})"
            + ("" if hw else ", which takes a while"))
    if opts.dry_run:
        for s, e in ranges:
            first_is_key, k = head_info(src, s)
            extra = (f" (re-encode {k - s:.2f}s to reach keyframe)"
                     if opts.exact and not first_is_key and k else "")
            log(f"    keep {s:.3f} -> {e:.3f}{extra}")
        return "planned", None

    outdir.mkdir(parents=True, exist_ok=True)
    # the result and the cut pieces (in the temp folder) each need about this much room;
    # a whole-video re-encode usually comes out smaller than its source
    kept = sum(e - s for s, e in ranges) / content_end if content_end else 1.0
    need = src.stat().st_size * min(kept, 1.0) * (0.6 if whole else 1.0)
    check_space([(outdir, need), (tempfile.gettempdir(), need)])
    suffix = (OUT_SUFFIXES[0] if ads else OUT_SUFFIXES[2] if crop_vf
              else OUT_SUFFIXES[3] if whole else OUT_SUFFIXES[1])
    stem = clean_output_name(opts.output_name) or f"{src.stem}{suffix}"
    fmt = output_format(opts.format, src)
    dst = unique_path(outdir / f"{stem}.{fmt}")
    if opts.output_name and dst.name != f"{stem}.{fmt}":
        log(f"    note: {stem}.{fmt} already exists, so the result is {dst.name}")
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpname:
            tmp = Path(tmpname)
            try:
                vsegs, asegs = build_tracks(src, ranges, tmp, opts.exact, vinfo, content_end,
                                            log, vf, progress, whole, opts.quality,
                                            opts.codec, opts.preset, hw, fmt)
            except ProcessingError as e:
                if not hw:
                    raise
                log(f"    note: hardware encoding failed ({str(e).splitlines()[-1][:120]}); "
                    "trying again with the CPU encoder")
                for old in tmp.glob("*.ts"):
                    old.unlink(missing_ok=True)
                vsegs, asegs = build_tracks(src, ranges, tmp, opts.exact, vinfo, content_end,
                                            log, vf, progress, whole, opts.quality,
                                            opts.codec, opts.preset, "", fmt)
            subs = build_subtitles(src, ranges, tmp, log, fmt) if opts.subtitles else []
            if opts.subtitles and not subs:
                log("    note: no subtitle track found" if fmt == "mkv"
                    else "    note: no text subtitle track found")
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
            if fmt == "mp4" and ((opts.codec == "h265" and whole) or (
                    vinfo.get("codec_name") == "hevc" and not whole)):
                sub_args += ["-tag:v", "hvc1"]         # the tag Apple players and TVs expect
            for k, (kind, srt, track) in enumerate(subs):
                inputs += ["-i", srt.name]
                maps += ["-map", f"{n}:0"]
                sub_args += [f"-c:s:{k}", "copy" if kind == "picture"
                             else "srt" if fmt == "mkv" else "mov_text"]
                sub_args += [f"-metadata:s:s:{k}", f"language={track['lang']}"]
                if track["title"]:                  # an MP4 shows the handler name
                    sub_args += [f"-metadata:s:s:{k}", ("title" if fmt == "mkv"
                                                        else "handler_name") + f"={track['title']}"]
                sub_args += [f"-disposition:s:{k}", "+".join(track["flags"]) or "0"]
                n += 1
            # the original's tags, and its chapters minus the ads, shifted to match
            tags = get_tags(src)
            chapters_out = retime_chapters(chapters, ranges, is_ad) if had_chapters else []
            if tags or chapters_out:
                write_ffmetadata(tmp / "meta.txt", tags, chapters_out)
                inputs += ["-f", "ffmetadata", "-i", "meta.txt"]
                maps += ["-map_metadata", str(n), "-map_chapters", str(n)]
                n += 1
            # TS holds AAC as ADTS, MP4 needs the AudioSpecificConfig
            a_final_args = []
            for k, codec in enumerate(audio_args(audio_streams(src), fmt=fmt)[1]):
                if codec == "aac":
                    a_final_args += [f"-bsf:a:{k}", "aac_adtstoasc"]
            run_ffmpeg(*inputs, *maps, "-output_ts_offset", f"{-BASE:.6f}", "-c", "copy",
                       *sub_args, *a_final_args,
                       *(["-movflags", "+faststart"] if fmt == "mp4" else []),
                       str(dst.resolve()), cwd=tmp)
    except BaseException:
        dst.unlink(missing_ok=True)             # never leave a half-written file behind
        raise
    log(f"    -> {dst}")
    return "done", dst


# ---------------------------------------------------------------- DVD

# Slides on a DVD can be tens of seconds apart; ffmpeg would treat any timestamp jump over
# 10 s on a disc as a glitch and delete the gap, squeezing a slideshow into seconds.
DVD_THRESHOLD = ["-dts_delta_threshold", "100000"]
MIN_TITLE_SECONDS = 120           # --title all skips anything shorter (menus, trailers)


def is_dvd_source(path):
    """True for a disc image (.iso), a folder holding VIDEO_TS, or a drive."""
    p = Path(path)
    try:
        if p.is_dir():
            return (p / "VIDEO_TS").is_dir() or p.name.upper() == "VIDEO_TS"
        if os.name == "nt" and re.fullmatch(r"[A-Za-z]:[\\/]?", str(path)):
            return True
        return p.suffix.lower() == ".iso" or stat.S_ISBLK(p.stat().st_mode)
    except OSError:
        return False


def optical_drives():
    """Optical drives of this computer as [(path, description, has_disc)]: /dev/sr0 and so
    on on Linux, drive letters such as D: on Windows (the Windows part is untested)."""
    found = []
    if os.name == "nt":
        try:
            import ctypes
            mask = ctypes.windll.kernel32.GetLogicalDrives()
            for i in range(26):
                letter = chr(65 + i) + ":"
                if mask >> i & 1 and ctypes.windll.kernel32.GetDriveTypeW(letter + "\\") == 5:
                    found.append((letter + "\\", "optical drive",
                                  os.path.isdir(letter + "\\VIDEO_TS")))
        except (AttributeError, OSError):
            pass
        return found
    for dev in sorted(Path("/dev").glob("sr[0-9]*")):
        try:
            if not stat.S_ISBLK(dev.stat().st_mode):
                continue
            sysdir = Path("/sys/block") / dev.name
            try:
                model = " ".join((sysdir / "device/model").read_text().split())
            except OSError:
                model = ""
            try:
                has_disc = int((sysdir / "size").read_text()) > 0
            except (OSError, ValueError):
                has_disc = True
            found.append((str(dev), model or "optical drive", has_disc))
        except OSError:
            continue
    return found


def dvd_root(path):
    """What ffmpeg should open: the folder that contains VIDEO_TS, or the image."""
    p = Path(path)
    return p.parent if p.is_dir() and p.name.upper() == "VIDEO_TS" else p


def is_drive(path):
    """A physical drive (/dev/sr0, D:\\), as opposed to an image or a folder."""
    p = Path(path)
    return bool(re.fullmatch(r"[A-Za-z]:[\\/]?", str(path))) if os.name == "nt" \
        else p.exists() and not p.is_file() and not p.is_dir()


@functools.lru_cache(maxsize=None)
def dvd_name(path):
    """A name for the disc: the file or folder name, or a drive's volume label."""
    p = dvd_root(path)
    if is_drive(p):
        label = ""
        if os.name != "nt":
            try:
                label = _run(["lsblk", "-dno", "LABEL", str(p)], timeout=10).strip()
            except (ProcessingError, subprocess.TimeoutExpired, OSError):
                pass
        label = re.sub(r'[\\/:*?"<>|]+', "_", label).strip()
        return label or "DVD"
    return p.name if p.is_dir() and p.name else p.stem or str(p)


def dvd_outdir(path):
    """Where results go by default: beside an image or folder, in the home folder for a drive."""
    return Path.home() if is_drive(path) else dvd_root(path).parent


def dvd_in_args(source, title, trim=True, threshold=True):
    """ffmpeg input options for one title. trim=False keeps the padding cells that ffmpeg
    normally drops, which a title made only of them needs before it can be opened.
    threshold=False leaves out the ffmpeg-only timestamp option, for ffprobe."""
    return [*(DVD_THRESHOLD if threshold else []), "-f", "dvdvideo",
            *([] if trim else ["-trim", "0"]), "-title", str(title)]


def check_dvd_support():
    try:
        demuxers = _run(["ffmpeg", "-hide_banner", "-demuxers"])
    except ProcessingError:
        demuxers = ""
    if "dvdvideo" not in demuxers:
        raise DependencyError(
            "Your ffmpeg can't read DVDs (it has no 'dvdvideo' reader).\n"
            "Install ffmpeg 7.1 or newer built with libdvdnav and libdvdread.\n"
            "Copy-protected discs also need libdvdcss, which is not included.")


def _fraction(text, default=0.0):
    try:
        a, _, b = str(text).partition("/")
        return float(a) / float(b or 1)
    except (ValueError, ZeroDivisionError):
        return default


def dvd_title_info(source, title):
    """What the disc says about one title: duration, chapters, picture, audio, subtitles.
    Raises ProcessingError (with "not found" in the text if the title doesn't exist).
    "trim" is False for a title that only opens with the padding cells kept (ffmpeg says it
    "looks empty": usually a half-second filler title, which is listed like any other)."""
    def probe(trim):
        return json.loads(_run(
            ["ffprobe", "-v", "error", *dvd_in_args(source, title, trim, threshold=False),
             "-show_entries", "format=duration:chapter=start_time,end_time:stream=index,codec_type,codec_name,"
             "width,height,r_frame_rate,sample_aspect_ratio,pix_fmt,channels:stream_tags=language",
             "-of", "json", str(dvd_root(source))], timeout=90))
    trim = True
    try:
        data = probe(True)
    except ProcessingError as e:
        if "looks empty" not in str(e):
            raise
        trim = False
        data = probe(False)
    streams = data.get("streams", [])
    video = next((x for x in streams if x.get("codec_type") == "video"), None)
    if not video:
        raise ProcessingError(f"title {title} has no video")
    lang = lambda x: x.get("tags", {}).get("language", "und")
    return {
        "title": title, "trim": trim,
        "duration": float(data["format"]["duration"]),
        "chapters": [(float(c["start_time"]), float(c["end_time"]))
                     for c in data.get("chapters", [])],
        "video": {"codec_name": video.get("codec_name", ""), "width": int(video["width"]),
                  "height": int(video["height"]), "pix_fmt": video.get("pix_fmt", "yuv420p"),
                  "fps": _fraction(video.get("r_frame_rate"), 29.97),
                  "fps_text": video.get("r_frame_rate", "30000/1001"),
                  "sar": video.get("sample_aspect_ratio", "")},
        "audio": [(x.get("codec_name", ""), int(x.get("channels") or 2), lang(x))
                  for x in streams if x.get("codec_type") == "audio"],
        "subtitles": [lang(x) for x in streams if x.get("codec_type") == "subtitle"],
    }


def dvd_scan(source, progress=None, stop=None):
    """Every title on the disc: a list of dvd_title_info dicts, with {"title": n, "error":
    text} for titles that can't be read (for example on a truncated image)."""
    check_dvd_support()
    titles = []
    for n in range(1, 100):
        if stop and stop():
            break
        if progress:
            progress(n)
        try:
            titles.append(dvd_title_info(source, n))
        except ProcessingError as e:
            if f"Title {n} not found" in str(e):
                break
            titles.append({"title": n, "error": str(e).splitlines()[-1]})
        except subprocess.TimeoutExpired:
            titles.append({"title": n, "error": "timed out"})
        if n >= 5 and not any("error" not in t for t in titles):
            break                                 # nothing readable: not worth going on
    if titles and not any("error" not in t for t in titles):
        raise ProcessingError(
            "can't read any title on this DVD. The last problem was:\n" + titles[-1]["error"]
            + "\nA copy-protected disc also needs libdvdcss.")
    return titles


def pick_titles(titles, spec):
    """Title numbers for a --title value: "auto" (the longest), "all" (every readable title
    of MIN_TITLE_SECONDS or more) or numbers like "1,3,5"."""
    good = [t for t in titles if "error" not in t]
    if spec in ("", "auto"):
        return [max(good, key=lambda t: t["duration"])["title"]] if good else []
    if spec == "all":
        return [t["title"] for t in good if t["duration"] >= MIN_TITLE_SECONDS]
    wanted = [int(x) for x in spec.split(",") if x.strip()]
    have = {t["title"] for t in good}
    missing = [n for n in wanted if n not in have]
    if missing:
        raise ProcessingError("no readable title " + ", ".join(map(str, missing)))
    return wanted


def format_duration(seconds):
    seconds = int(round(seconds))
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def process_dvd(source, title, outdir, opts, log=print, progress=None):
    """Convert one DVD title to an MP4 (always a full re-encode). Returns ("done", path) or
    ("planned", None); raises ProcessingError. Slideshow-style discs (a still every few
    seconds, such as audio books) are handled: the gaps between stills are kept."""
    source, outdir = dvd_root(source), Path(outdir)
    check_dvd_support()
    info = dvd_title_info(source, title)
    v, dur = info["video"], info["duration"]
    name = dvd_name(source)
    log(f"{name}, title {title}: {format_duration(dur)}, {v['width']}x{v['height']}, "
        f"{len(info['audio'])} audio track(s), {len(info['chapters'])} chapter(s)")
    fmt = output_format(opts.format, source, disc=True, subtitles=opts.subtitles)
    if opts.skip_start or opts.skip_end:
        log("    note: DVD titles are converted whole; skip start and end are not used")
    if opts.subtitles and fmt == "mp4":
        log("    note: DVD subtitles are pictures, which an MP4 can't hold; choose MKV "
            "output to keep them")
    vinfo = {"width": v["width"], "height": v["height"], "pix_fmt": v["pix_fmt"],
             "codec_name": v["codec_name"]}
    in_args = dvd_in_args(source, title, info.get("trim", True))

    # a still every few seconds (an audio book, say) rather than moving pictures?
    stills = False
    try:
        window = min(120.0, dur)
        text = _run(["ffmpeg", "-hide_banner", "-v", "info", *in_args, "-t", f"{window:.0f}",
                     "-i", str(source), "-map", "0:v:0", "-vf", "mpdecimate,showinfo",
                     "-f", "null", "-"], want_stderr=True, timeout=180)
        stills = text.count("pts_time:") / max(window, 1.0) < 0.5
    except (ProcessingError, subprocess.TimeoutExpired):
        pass
    if stills:
        log("    slideshow-style disc (a still picture every few seconds): encoding "
            "at a constant frame rate, tuned for stills")

    if opts.auto_crop:
        found = detect_crop(source, vinfo, [(0.0, dur)], in_args=in_args,
                            log=lambda m: log("    automatic crop: " + m))
        opts = replace(opts, auto_crop=False, crop_left=found[0], crop_right=found[1],
                       crop_top=found[2], crop_bottom=found[3])
        log("    automatic crop: " + (f"left {found[0]}, right {found[1]}, top {found[2]}, "
                                      f"bottom {found[3]}" if any(found)
                                      else "no unchanging borders found"))
    filters, size = [], (v["width"], v["height"])
    if opts.deinterlace == "auto":
        filters.append("yadif=0:-1:1")              # only frames flagged as interlaced
    elif opts.deinterlace == "always":
        filters.append("yadif=0:-1:0")
    if opts.crop_active:
        crop_vf, size = crop_filter(opts, vinfo, log)
        filters.append(crop_vf)
    if opts.max_height > 0 and size[1] > opts.max_height:
        filters.append(scale_filter(opts.max_height))
        size = (round(size[0] * opts.max_height / size[1] / 2) * 2, opts.max_height)

    audio = info["audio"]
    if opts.dvd_audio:
        if not 1 <= opts.dvd_audio <= len(audio):
            raise ProcessingError(f"title {title} has no audio track {opts.dvd_audio}")
        audio = [audio[opts.dvd_audio - 1]]
    a_args, _ = audio_args([(c, ch) for c, ch, _lang in audio], log, fmt)
    amap = (["-map", "0:a"] if not opts.dvd_audio else
            ["-map", f"0:a:{opts.dvd_audio - 1}"]) if audio else []

    hw = pick_hardware(opts.hardware, opts.codec, "yuv420p", log)
    enc, crf, speed = encoder_args(vinfo, True, opts.quality, opts.codec, opts.preset, hw=hw)
    hevc = opts.codec == "h265"
    if stills and not hevc and not hw:
        enc += ["-tune", "stillimage"]
    if hevc and fmt == "mp4":
        enc += ["-tag:v", "hvc1"]
    sub_langs = info["subtitles"] if opts.subtitles and fmt == "mkv" else []
    if sub_langs:
        log(f"    subtitles: {len(sub_langs)} picture track(s) ({', '.join(sub_langs)}) copied")
    log(f"    picture: {v['width']}x{v['height']} -> {size[0]}x{size[1]}"
        + (f"  ({','.join(filters)})" if filters else "")
        + f", {'H.265' if hevc else 'H.264'} CRF {crf}, preset {speed}"
        + (", NVIDIA NVENC" if hw else "") + f", {v['fps_text']} fps")
    if opts.dry_run:
        return "planned", None

    outdir.mkdir(parents=True, exist_ok=True)
    check_space([(outdir, dur * 400_000)])                 # about 3 Mbit/s, generously
    stem = clean_output_name(opts.output_name) or f"{name} - title {title:02d}"
    dst = unique_path(outdir / f"{stem}.{fmt}")
    if opts.output_name and dst.name != f"{stem}.{fmt}":
        log(f"    note: {stem}.{fmt} already exists, so the result is {dst.name}")
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpname:
            meta = Path(tmpname) / "meta.txt"
            write_ffmetadata(meta, {"title": f"{name} - title {title}"},
                             [(a, b, f"Chapter {i}")
                              for i, (a, b) in enumerate(info["chapters"], 1)])
            def convert(encoder):
                args = [*in_args, "-i", str(source), "-f", "ffmetadata", "-i", str(meta),
                        "-map", "0:v:0", *amap, *(["-map", "0:s"] if sub_langs else []),
                        "-map_metadata", "1", "-map_chapters", "1",
                        *(["-vf", ",".join(filters)] if filters else []), *encoder,
                        "-fps_mode", "cfr", "-r", v["fps_text"],
                        "-c:a", "copy", *a_args,
                        *(["-c:s", "copy"] if sub_langs else []),
                        *[x for k, lang in enumerate(sub_langs)
                          for x in (f"-metadata:s:s:{k}", f"language={lang}")],
                        *(["-movflags", "+faststart"] if fmt == "mp4" else []), str(dst)]
                run_ffmpeg_progress(*args, on_time=(lambda t: progress(min(t / dur, 1.0)))
                                    if progress else None)
            try:
                convert(enc)
            except ProcessingError as e:
                if not hw:
                    raise
                log(f"    note: hardware encoding failed ({str(e).splitlines()[-1][:120]}); "
                    "trying again with the CPU encoder")
                cpu, _, _ = encoder_args(vinfo, True, opts.quality, opts.codec, opts.preset)
                if stills and not hevc:
                    cpu += ["-tune", "stillimage"]
                if hevc and fmt == "mp4":
                    cpu += ["-tag:v", "hvc1"]
                convert(cpu)
    except BaseException:
        dst.unlink(missing_ok=True)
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


def trusted_ads(src, opts):
    """The ad stretches of a file that are safe to remember: those the person gave with
    --cut, or the file's own ad chapters when the picture confirms every mark. Else []."""
    if opts.marks is not None:
        return clean_marks(opts.marks, get_chapters(src)[1])
    rx = re.compile(opts.pattern, re.I)
    chapters, duration = get_chapters(src)
    is_ad = lambda t: bool(rx.search(t))                       # noqa: E731
    result = check_marks(src, chapters, is_ad, duration)
    if marks_summary(result)[0] != "ok" or any(m["state"] != "ok" for m in result):
        return []
    return ad_spans(chapters, is_ad)


def cut_span(text):
    """argparse type for --cut: "START-END" in seconds or h:mm:ss."""
    start, dash, end = text.partition("-")
    try:
        a, b = parse_time(start), parse_time(end)
    except ValueError:
        a = b = -1.0
    if not dash or b <= a or a < 0:
        raise argparse.ArgumentTypeError(f"{text!r}: use START-END, such as 1010-1146.5 or "
                                         "16:50-19:06 (the end after the start)")
    return [a, b]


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


def print_titles(disc, titles):
    print(f"{dvd_name(disc)}: {len(titles)} title(s)")
    print(f"{'Title':>5}  {'Length':>8}  {'Chapters':>8}  {'Picture':<9}  Audio")
    for t in titles:
        if "error" in t:
            print(f"{t['title']:>5}  (can't be read: {t['error']})")
            continue
        v = t["video"]
        audio = ", ".join(f"{c} {ch}ch {lang}" for c, ch, lang in t["audio"]) or "-"
        subs = f"; subtitles: {', '.join(t['subtitles'])}" if t["subtitles"] else ""
        print(f"{t['title']:>5}  {format_duration(t['duration']):>8}  {len(t['chapters']):>8}  "
              f"{v['width']}x{v['height']:<4}  {audio}{subs}")


def main():
    global ADS_LIBRARY
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"video-cleanup {__version__}")
    ap.add_argument("inputs", nargs="+", type=Path, metavar="INPUT",
                    help="video file, folder containing video files, or a DVD (an .iso, a "
                         "folder with VIDEO_TS, or a drive)")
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
    ap.add_argument("--auto-crop", action="store_true",
                    help="find the borders that never change (black bars, static margins) and crop "
                         "them (re-encodes the whole video); "
                         "with --dry-run it only reports what it found")
    ap.add_argument("--max-height", type=nonneg_int, default=0, metavar="PX",
                    help="scale the picture down to at most PX high (re-encodes the whole "
                         "video; smaller pictures are left alone)")
    ap.add_argument("--codec", choices=("h264", "h265"), default="h264",
                    help="video codec when the whole video is re-encoded; h265 gives "
                         "smaller files but fewer players can play it (default h264)")
    ap.add_argument("--preset", choices=PRESETS, metavar="NAME",
                    help="encoder speed: " + ", ".join(PRESETS) + ". Slower gives a "
                         "smaller file at the same quality (default: medium for a whole "
                         "video, slow next to cuts)")
    ap.add_argument("--hardware", choices=HARDWARE, default="off", metavar="MODE",
                    help="use the graphics card for whole-video re-encodes (much faster): "
                         "off (default), auto (use it if it works) or nvenc (NVIDIA; says so "
                         "in the log when it can't). Files are a bit larger than the CPU "
                         "encoder's at the same quality. Cuts next to ads always use the CPU")
    ap.add_argument("--format", choices=FORMATS, default="mp4", metavar="FORMAT",
                    help="output file type: mp4 (default), mkv (keeps DVD/Blu-ray picture "
                         "subtitles and DTS audio) or auto (mkv for an .mkv input, else mp4)")
    ap.add_argument("--detect", action="store_true",
                    help="don't cut anything: look through each whole file for likely ad breaks "
                         "(black, silent seams around stretches of fast shot changes) and print "
                         "them as --cut options. Takes several minutes for a film. A guess: "
                         "check it (the window's Review ad breaks shows the frames) before "
                         "cutting")
    ap.add_argument("--cut", action="append", default=[], metavar="START-END", type=cut_span,
                    help="remove this stretch (times as seconds or h:mm:ss, such as "
                         "--cut 1010-1146.5 or --cut 16:50-19:06); repeat for more. Replaces "
                         "the file's own ad chapters, so use it for one file")
    ap.add_argument("--recognise", "--recognize", dest="recognise", action="store_true",
                    help="don't cut anything: list the stretches of each file that are ads "
                         "remembered from earlier files (--remember-ads). Takes seconds")
    ap.add_argument("--remember-ads", action="store_true",
                    help="after cutting a file, remember the sound of the ads that were cut so "
                         "they can be recognised in other files. Done only when the picture "
                         "confirms the marks (see --check-marks) or the cuts came from --cut")
    ap.add_argument("--ads-library", type=Path, metavar="FILE",
                    help=f"where the remembered ads are kept (default: {ADS_LIBRARY})")
    ap.add_argument("--check-marks", action="store_true",
                    help="don't cut anything: look at the picture and sound around each ad "
                         "mark and say whether a black, silent seam is there (a mark that "
                         "isn't can cut film or leave ad). Takes seconds per file")
    ap.add_argument("--list-titles", action="store_true",
                    help="DVD: list the titles on the disc and stop")
    ap.add_argument("--title", default="auto", metavar="N",
                    help="DVD: which title(s) to convert: a number, a list like 1,3,5, 'all' "
                         "(every title of 2 minutes or more) or 'auto' (the longest; default)")
    ap.add_argument("--audio-track", type=nonneg_int, default=0, metavar="N",
                    help="DVD: convert only audio track N (default: all tracks)")
    ap.add_argument("--deinterlace", choices=("auto", "off", "always"), default="auto",
                    help="DVD: 'auto' deinterlaces frames flagged as interlaced (default), "
                         "'always' deinterlaces every frame, 'off' leaves the picture alone")
    ap.add_argument("--output-name", metavar="NAME", default="",
                    help="name for the output file, without .mp4 (only when one file comes "
                         "out; default: automatic, such as '<name> (no ads)')")
    ap.add_argument("--keep-ads", action="store_true",
                    help="do not remove the advertisement chapters (for use with the other "
                         "options, such as --crop-left or --skip-start)")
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

    opts = Options(remove_ads=not args.keep_ads, exact=not args.keyframe_cuts, skip_start=args.skip_start,
                   skip_end=args.skip_end, subtitles=args.subtitles,
                   pattern=args.pattern, dry_run=args.dry_run,
                   crop_left=args.crop_left, crop_right=args.crop_right,
                   crop_top=args.crop_top, crop_bottom=args.crop_bottom,
                   reencode=args.reencode, quality=args.quality,
                   preset=args.preset, codec=args.codec, max_height=args.max_height,
                   auto_crop=args.auto_crop, deinterlace=args.deinterlace,
                   dvd_audio=args.audio_track, output_name=args.output_name,
                   hardware=args.hardware, format=args.format,
                   marks=args.cut or None)
    try:
        clean_output_name(args.output_name)
    except ValueError as e:
        sys.exit(f"error: bad --output-name: {e}")
    if args.ads_library:
        ADS_LIBRARY = args.ads_library
    discs = [p for p in args.inputs if is_dvd_source(p)]
    files = [p for p in args.inputs if p not in discs]
    try:
        re.compile(opts.pattern)
        check_dependencies(opts.exact or opts.transforms or bool(discs),
                           hevc=opts.codec == "h265")
        if discs:
            check_dvd_support()
    except re.error as e:
        sys.exit(f"error: bad --pattern regex: {e}")
    except DependencyError as e:
        sys.exit(f"error: {e}")

    items = gather_inputs(files, args.recursive) if files else []
    if not items and not discs:
        sys.exit("error: no input files")
    if args.output_name and not args.list_titles and len(items) + len(discs) > 1:
        sys.exit("error: --output-name needs exactly one file to come out")
    ok = True
    if args.cut and len(items) + len(discs) != 1:
        sys.exit("error: --cut needs exactly one file")
    if args.cut and discs:
        sys.exit("error: --cut is for files, not discs")
    if args.detect:
        for disc in discs:
            print(f"{dvd_name(disc)}: a disc has no ad breaks to look for")
        for src, _rel in items:
            try:
                duration = get_chapters(src)[1]
                last = [-1]

                def show(f, name=src.name):
                    if sys.stderr.isatty() and int(f * 100) != last[0]:
                        last[0] = int(f * 100)
                        print(f"\r{name}: looking for ads... {last[0]}%", end="",
                              file=sys.stderr, flush=True)
                breaks = detect_breaks(src, duration, show)
                known = find_known(src)
                breaks = combine_breaks(breaks, known)
                if sys.stderr.isatty():
                    print("\r" + " " * 70 + "\r", end="", file=sys.stderr)
            except ProcessingError as e:
                print(f"{src.name}: failed: {e}", file=sys.stderr)
                ok = False
                continue
            if not breaks:
                print(f"{src.name}: no likely ad breaks found")
                continue
            total = sum(b - a for a, b in breaks)
            print(f"{src.name}: {len(breaks)} likely ad break{'s' if len(breaks) != 1 else ''} "
                  f"({total:.0f} s){', including ads seen before' if known else ''}:")
            for a, b in breaks:
                print(f"  {format_time(a)} - {format_time(b)}  ({b - a:.0f} s)")
            print("  to cut them: " + " ".join(f"--cut {a:.1f}-{b:.1f}" for a, b in breaks))
        sys.exit(0 if ok else 1)
    if args.recognise:
        entries = load_ads()
        if not entries:
            print("no ads are remembered yet (cut files with --remember-ads, or use the window)")
        for src, _rel in items:
            try:
                known = find_known(src, entries) if entries else []
            except ProcessingError as e:
                print(f"{src.name}: failed: {e}", file=sys.stderr)
                ok = False
                continue
            print(f"{src.name}: " + (f"{len(known)} stretch{'es' if len(known) != 1 else ''} "
                                     "of ads seen before:" if known else "no ads seen before"))
            for a, b in known:
                print(f"  {format_time(a)} - {format_time(b)}  ({b - a:.0f} s)")
        sys.exit(0 if ok else 1)
    if args.check_marks:
        for disc in discs:
            print(f"{dvd_name(disc)}: a disc has no ad marks to check")
        rx = re.compile(opts.pattern, re.I)
        for src, _rel in items:
            try:
                chapters, duration = get_chapters(src)
                result = check_marks(src, chapters, lambda t: bool(rx.search(t)), duration)
            except ProcessingError as e:
                print(f"{src.name}: failed: {e}", file=sys.stderr)
                ok = False
                continue
            level, text = marks_summary(result)
            print(f"{src.name}: {text}")
            for m in result:
                print(f"  {describe_mark(m)}")
        sys.exit(0 if ok else 1)
    for disc in discs:
        try:
            titles = dvd_scan(disc)
            if args.list_titles:
                print_titles(disc, titles)
                continue
            numbers = pick_titles(titles, args.title)
            if not numbers:
                raise ProcessingError("no title to convert (try --list-titles)")
            if args.output_name and (len(numbers) > 1 or len(args.inputs) > 1):
                sys.exit("error: --output-name needs exactly one file to come out")
            if args.title == "auto" and len(titles) > 1:
                print(f"{dvd_name(disc)}: using the longest title ({numbers[0]}); "
                      "--list-titles shows them all, --title picks others")
        except ProcessingError as e:
            print(f"{disc}: failed: {e}", file=sys.stderr)
            ok = False
            continue
        for number in numbers:
            outdir = args.outdir or dvd_outdir(disc)
            try:
                process_dvd(disc, number, outdir, opts)
            except ProcessingError as e:
                print(f"{dvd_name(disc)} title {number}: failed: {e}", file=sys.stderr)
                ok = False
    if args.list_titles and not files:
        sys.exit(0 if ok else 1)


    for src, rel in items:
        outdir = args.outdir / rel if args.outdir else src.parent
        try:
            spans = trusted_ads(src, opts) if args.remember_ads else None
            status, _detail = process(src, outdir, opts)
            if status == "done" and args.remember_ads:
                if spans:
                    added, again = learn_ads(src, spans)
                    print(f"{src.name}: remembered {added} new ad stretch"
                          f"{'es' if added != 1 else ''}"
                          + (f", {again} seen before" if again else ""))
                else:
                    print(f"{src.name}: ads not remembered (the picture doesn't confirm the marks)")
        except ProcessingError as e:
            print(f"{src.name}: failed: {e}", file=sys.stderr)
            ok = False
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
