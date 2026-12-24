"""Automated tests for Video Cleanup. Run from the project folder with

    python3 -m unittest discover -s tests -v

The tests make their own small test videos with ffmpeg (about 20 seconds of set-up), so
they need ffmpeg and ffprobe with libx264. Tests that need an optional encoder (H.265, VP9,
FLAC) or one of the files in private_samples/ skip themselves when it is missing.
"""
import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import video_cleanup as vc                                           # noqa: E402

SAMPLES = ROOT / "private_samples"
FRAMES = 1020          # 34 s at 30 fps: the 40 s test video minus its 6 s advertisement
WORK = None            # folder holding the generated test videos
LOG = []


def ff(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", *args], check=True,
                   stdin=subprocess.DEVNULL)


def probe(path, entries, stream=None, fmt=False):
    cmd = ["ffprobe", "-v", "error", "-of", "json", "-show_entries", entries]
    if stream:
        cmd += ["-select_streams", stream]
    data = json.loads(subprocess.run([*cmd, str(path)], capture_output=True, text=True,
                                     check=True).stdout)
    return data["format"] if fmt else data.get("streams", [])


def duration(path):
    return float(probe(path, "format=duration", fmt=True)["duration"])


def codecs(path):
    return [(s["codec_type"], s["codec_name"]) for s in probe(path, "stream=codec_type,codec_name")]


def size(path):
    s = probe(path, "stream=width,height", "v:0")[0]
    return s["width"], s["height"]


def frame_times(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "frame=pts_time", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True, check=True).stdout
    return sorted(float(x.strip(",")) for x in out.split())


def chapters(path):
    data = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_chapters", "-of", "json", str(path)],
        capture_output=True, text=True, check=True).stdout)
    return [(float(c["start_time"]), float(c["end_time"]), c.get("tags", {}).get("title", ""))
            for c in data["chapters"]]


def psnr_frames(a, na, b, nb):
    """PSNR of frame number na of a against frame number nb of b."""
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-i", str(a), "-i", str(b),
                        "-lavfi", f"[0:v]select=eq(n\\,{na}),setpts=PTS-STARTPTS[x];"
                        f"[1:v]select=eq(n\\,{nb}),setpts=PTS-STARTPTS[y];"
                        "[x][y]psnr", "-frames:v", "1", "-f", "null", "-"],
                       capture_output=True, text=True)
    m = re.search(r"average:(\S+)", r.stderr)
    return float("inf") if m.group(1) == "inf" else float(m.group(1))


def has_encoder(name):
    out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True,
                         text=True).stdout
    return re.search(rf"\s{name}\s", out) is not None


def run(src, opts=None, outdir=None):
    """process() one file; returns (kind, output path, log text)."""
    lines = []
    kind, detail = vc.process(src, outdir or WORK / "out", opts or vc.Options(),
                              log=lines.append)
    return kind, detail, "\n".join(lines)


def pgs_file(path, cues, x=40, y=280, w=200, h=40):
    """A PGS subtitle file: a white box on screen from each cue's start to its end."""
    import struct

    def seg(kind, t, payload):
        return b"PG" + struct.pack(">IIBH", int(t * 90000), 0, kind, len(payload)) + payload
    out, n = b"", 0
    for start, end in cues:
        rle = (bytes([0x00, 0xC0 | (w >> 8), w & 255, 1]) + b"\x00\x00") * h
        out += (seg(0x16, start, struct.pack(">HHBHBBBB", 640, 360, 0x10, n, 0x80, 0, 0, 1)
                    + struct.pack(">HBBHH", 0, 0, 0, x, y))
                + seg(0x17, start, struct.pack(">BBHHHH", 1, 0, x, y, w, h))
                + seg(0x14, start, struct.pack(">BB", 0, 0) + bytes([1, 235, 128, 128, 255]))
                + seg(0x15, start, struct.pack(">HBB", 0, 0, 0xC0)
                      + struct.pack(">I", len(rle) + 4)[1:] + struct.pack(">HH", w, h) + rle)
                + seg(0x80, start, b""))
        out += seg(0x16, end, struct.pack(">HHBHBBBB", 640, 360, 0x10, n + 1, 0, 0, 0, 0)) \
            + seg(0x80, end, b"")
        n += 2
    Path(path).write_bytes(out)


PGS_CUES = [(2, 4), (8, 9), (11, 12), (15, 17), (20, 22), (30, 32)]    # (15, 17) spans the ad's end


def setUpModule():
    global WORK
    try:
        vc.check_dependencies(True)
    except vc.DependencyError as e:
        raise unittest.SkipTest(str(e))
    WORK = Path(tempfile.mkdtemp(prefix="vc-tests-"))
    meta = WORK / "meta.txt"
    meta.write_text(
        ";FFMETADATA1\ntitle=Test show\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=10000\ntitle=Intro\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=10000\nEND=16000\ntitle=Advertisement\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=16000\nEND=40000\ntitle=Main\n")
    # 40 s, keyframes every 1.5 s so that neither cut falls on one; 6 s ad at 10-16 s
    ff("-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=40",
       "-f", "lavfi", "-i", "sine=f=440:r=44100:d=40", "-i", str(meta),
       "-map", "0:v", "-map", "1:a", "-map_metadata", "2", "-map_chapters", "2",
       "-c:v", "libx264", "-preset", "ultrafast", "-g", "45", "-bf", "0", "-pix_fmt", "yuv420p",
       "-c:a", "aac", "-b:a", "96k", str(WORK / "base.mp4"))
    # the same, but the ad runs from 10.012 s to 16.018 s: between frames, not on them
    off = WORK / "meta_off.txt"
    off.write_text(meta.read_text().replace("END=10000", "END=10012")
                   .replace("START=10000", "START=10012").replace("END=16000", "END=16018")
                   .replace("START=16000", "START=16018"))
    ff("-i", str(WORK / "base.mp4"), "-i", str(off), "-map", "0", "-map_metadata", "1",
       "-map_chapters", "1", "-c", "copy", str(WORK / "offgrid.mp4"))
    # like base.mp4 but with a black, silent second at each seam (9.5-10.5 s and 15.5-16.5 s),
    # as a broadcast recording has; seams_early.mp4 marks the ad's start 4 s too early
    gap = "between(t,9.5,10.5)+between(t,15.5,16.5)"
    ff("-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=40",
       "-f", "lavfi", "-i", "sine=f=440:r=44100:d=40", "-i", str(meta),
       "-vf", f"drawbox=x=0:y=0:w=iw:h=ih:color=black:t=fill:enable='{gap}'",
       "-af", f"volume=0:enable='{gap}'",
       "-map", "0:v", "-map", "1:a", "-map_metadata", "2", "-map_chapters", "2",
       "-c:v", "libx264", "-preset", "ultrafast", "-g", "45", "-bf", "0", "-pix_fmt", "yuv420p",
       "-c:a", "aac", "-b:a", "96k", str(WORK / "seams.mp4"))
    early = WORK / "meta_early.txt"
    early.write_text(meta.read_text().replace("END=10000", "END=6000")
                     .replace("START=10000", "START=6000"))
    ff("-i", str(WORK / "seams.mp4"), "-i", str(early), "-map", "0", "-map_metadata", "1",
       "-map_chapters", "1", "-c", "copy", str(WORK / "seams_early.mp4"))
    # 80 s: a calm film for 20 s, an ad (a new colour every second) for 20 s, the film again;
    # a black, silent 0.6 s at each seam (19.7-20.3 s and 39.7-40.3 s)
    cols = ["0xff0000", "0x00ff00", "0x0000ff", "0xffff00", "0xff00ff", "0x00ffff", "0xffffff",
            "0x808080", "0xff8000", "0x8000ff"]
    ins = ["-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=20"]
    for i in range(20):
        ins += ["-f", "lavfi", "-i", f"color=c={cols[i % 10]}:s=320x180:r=30:d=1"]
    ins += ["-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=40",
            "-f", "lavfi", "-i", "sine=f=440:r=44100:d=80"]
    seam = "between(t,19.7,20.3)+between(t,39.7,40.3)"
    ff(*ins, "-filter_complex",
       "".join(f"[{i}:v]" for i in range(22)) + "concat=n=22:v=1:a=0,"
       f"drawbox=x=0:y=0:w=iw:h=ih:color=black:t=fill:enable='{seam}'[v];"
       f"[22:a]volume=0:enable='{seam}'[a]", "-map", "[v]", "-map", "[a]",
       "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-pix_fmt", "yuv420p",
       "-c:a", "aac", str(WORK / "adbreak.mp4"))
    # a picture of changing noise inside static grey margins: 80 px each side
    ff("-f", "lavfi", "-i", "color=black:s=480x360:r=30:d=8,noise=alls=100:allf=t,"
       "pad=640:360:80:0:color=0x303030", "-f", "lavfi", "-i", "sine=f=330:r=44100:d=8",
       "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-pix_fmt", "yuv420p",
       "-c:a", "aac", str(WORK / "margins.mp4"))
    # moving noise over the whole frame: nothing to crop
    ff("-f", "lavfi", "-i", "color=black:s=640x360:r=30:d=4,noise=alls=100:allf=t",
       "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-pix_fmt", "yuv420p",
       str(WORK / "full.mp4"))
    # the same as base.mp4 in Matroska, with other audio
    ff("-i", str(WORK / "base.mp4"), "-map", "0:v", "-map", "0:a", "-map_chapters", "0",
       "-c", "copy", str(WORK / "aac.mkv"))
    ff("-i", str(WORK / "base.mp4"), "-map", "0:v", "-map", "0:a", "-map_chapters", "0",
       "-c:v", "copy", "-c:a", "ac3", str(WORK / "ac3.mkv"))
    if has_encoder("flac"):
        ff("-i", str(WORK / "base.mp4"), "-map", "0:v", "-map", "0:a", "-map_chapters", "0",
           "-c:v", "copy", "-c:a", "flac", str(WORK / "flac.mkv"))
    if has_encoder("libvpx-vp9"):
        ff("-i", str(WORK / "base.mp4"), "-map", "0:v", "-map", "0:a", "-map_chapters", "0",
           "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-g", "45",
           "-c:a", "copy", str(WORK / "vp9.mkv"))
    # subtitles: one cue before the ad, one inside it, one after it
    srt = WORK / "s.srt"
    srt.write_text("1\n00:00:02,000 --> 00:00:04,000\nbefore\n\n"
                   "2\n00:00:11,000 --> 00:00:14,000\ninside the ad\n\n"
                   "3\n00:00:20,000 --> 00:00:22,000\nafter\n\n")
    ff("-i", str(WORK / "base.mp4"), "-i", str(srt), "-map", "0", "-map", "1", "-c", "copy",
       "-c:s", "mov_text", str(WORK / "subs.mp4"))


    # three text tracks with names and flags, as a downloaded Matroska file has them
    (WORK / "t2.srt").write_text("1\n00:00:03,000 --> 00:00:05,000\nhola\n\n"
                                 "2\n00:00:12,000 --> 00:00:14,000\nanuncio\n\n"
                                 "3\n00:00:20,000 --> 00:00:22,000\ndespues\n\n")
    ff("-i", str(WORK / "base.mp4"), "-i", str(srt), "-i", str(WORK / "t2.srt"), "-i", str(srt),
       "-map", "0:v", "-map", "0:a", "-map", "1", "-map", "2", "-map", "3", "-map_chapters", "0",
       "-c:v", "copy", "-c:a", "copy", "-c:s", "srt",
       "-metadata:s:s:0", "language=eng", "-metadata:s:s:0", "title=English",
       "-metadata:s:s:1", "language=spa", "-metadata:s:s:1", "title=Español (forzado)",
       "-metadata:s:s:2", "language=eng", "-metadata:s:s:2", "title=English SDH",
       "-disposition:s:0", "default", "-disposition:s:1", "forced",
       "-disposition:s:2", "hearing_impaired", str(WORK / "subflags.mkv"))
    # picture subtitles: a PGS track and a DVD-style track (made from it), the ad at 10-16 s
    try:
        pgs_file(WORK / "t.sup", PGS_CUES)
        ff("-copyts", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=40",
           "-f", "lavfi", "-i", "sine=f=440:r=44100:d=40", "-i", str(meta),
           "-i", str(WORK / "t.sup"), "-i", str(WORK / "t.sup"),
           "-map", "0:v", "-map", "1:a", "-map", "3:s", "-map", "4:s", "-map_metadata", "2",
           "-map_chapters", "2", "-c:v", "libx264", "-preset", "ultrafast", "-g", "45",
           "-bf", "0", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k",
           "-c:s:0", "copy", "-c:s:1", "dvdsub",
           "-metadata:s:s:0", "language=eng", "-metadata:s:s:0", "title=English PGS",
           "-metadata:s:s:1", "language=spa", "-metadata:s:s:1", "title=Spanish DVD",
           "-disposition:s:0", "default", "-disposition:s:1", "forced",
           str(WORK / "picsubs.mkv"))
    except Exception:
        (WORK / "picsubs.mkv").unlink(missing_ok=True)            # the tests skip themselves
    # DTS audio (which an MP4 can't hold) in a Matroska file
    if has_encoder("dca"):
        ff("-i", str(WORK / "base.mp4"), "-f", "lavfi", "-i", "sine=f=440:r=48000:d=40",
           "-map", "0:v", "-map", "1:a", "-map_chapters", "0",
           "-c:v", "copy", "-c:a", "dca", "-strict", "-2", "-b:a", "384k", str(WORK / "dts.mkv"))


def tearDownModule():
    if WORK:
        shutil.rmtree(WORK, ignore_errors=True)


class CuttingMp4(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.kind, cls.out, cls.log = run(WORK / "base.mp4")

    def test_result(self):
        self.assertEqual(self.kind, "done")
        self.assertTrue(self.out.name.endswith("(no ads).mp4"))

    def test_length_is_the_video_minus_the_ad(self):
        self.assertAlmostEqual(duration(self.out), 34.0, delta=0.1)

    def test_no_frame_lost_or_repeated(self):
        times = frame_times(self.out)
        self.assertEqual(len(times), FRAMES)
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertLess(max(gaps), 0.045)
        self.assertGreater(min(gaps), 0.02)

    def test_audio_and_video_end_together(self):
        v = float(probe(self.out, "stream=duration", "v:0")[0]["duration"])
        a = float(probe(self.out, "stream=duration", "a:0")[0]["duration"])
        self.assertAlmostEqual(v, a, delta=0.06)

    def test_pictures_come_from_the_right_places(self):
        # test pattern shows the time, so a wrong cut or an offset gives a low PSNR
        base = WORK / "base.mp4"
        # (frame in the output, frame in the source): the ad is source frames 300-479
        for out_n, src_n in ((150, 150), (290, 290), (310, 490), (600, 780), (990, 1170)):
            self.assertGreater(psnr_frames(self.out, out_n, base, src_n), 30, f"frame {out_n}")

    def test_chapters_are_kept_and_retimed(self):
        titles = [(round(s), round(e), t) for s, e, t in chapters(self.out)
                  if t in ("Intro", "Main")]
        self.assertEqual(titles, [(0, 10, "Intro"), (10, 34, "Main")])
        self.assertNotIn("Advertisement", [t for _, _, t in chapters(self.out)])

    def test_tags_are_kept(self):
        tags = probe(self.out, "format_tags=title", fmt=True)["tags"]
        self.assertEqual(tags["title"], "Test show")

    def test_streams_are_copied(self):
        self.assertEqual([c for c in codecs(self.out) if c[0] != "data"],
                         [("video", "h264"), ("audio", "aac")])

    def test_never_overwrites(self):
        _, again, _ = run(WORK / "base.mp4")
        self.assertNotEqual(again, self.out)
        self.assertTrue(self.out.exists() and again.exists())


class CutsBetweenFrames(unittest.TestCase):
    """Cuts that fall between two frames once let the stretch re-encoded next to the cut
    take one frame too many, leaving two frames with the same timestamp."""

    def test_frames_stay_evenly_spaced(self):
        _, out, _ = run(WORK / "offgrid.mp4", vc.Options(), WORK / "off")
        times = frame_times(out)
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertGreater(min(gaps), 0.02, "a frame appears twice")
        self.assertLess(max(gaps), 0.045, "a frame is missing")
        self.assertAlmostEqual(len(times) / 30, 40 - 6.006, delta=0.07)

    def test_the_cut_is_where_the_chapter_says(self):
        _, out, _ = run(WORK / "offgrid.mp4", vc.Options(), WORK / "off2")
        base = WORK / "base.mp4"
        # the last frame before the ad is source frame 300 (10.0 s); the first after it is
        # the one at 16.033 s (frame 481)
        self.assertGreater(psnr_frames(out, 300, base, 300), 30)
        self.assertGreater(psnr_frames(out, 301, base, 481), 30)


class OutputName(unittest.TestCase):
    def test_cleaning(self):
        clean = vc.clean_output_name
        self.assertEqual(clean(""), "")
        self.assertEqual(clean("   "), "")
        self.assertEqual(clean("  My Show S01E01.MP4 "), "My Show S01E01")
        self.assertEqual(clean("a.b.c"), "a.b.c")
        self.assertEqual(clean("name. "), "name")
        for bad in ("a/b", "a\\b", "x:y", "what?", "a*b", 'q"q', "<a>", "a|b", "tab\there",
                    "...", ".mp4", "x" * 201):
            with self.assertRaises(ValueError, msg=bad):
                clean(bad)

    def test_a_chosen_name_is_used(self):
        kind, out, _ = run(WORK / "base.mp4", vc.Options(output_name="Episode 1.mp4"),
                           WORK / "named")
        self.assertEqual(out.name, "Episode 1.mp4")
        self.assertAlmostEqual(duration(out), 34.0, delta=0.1)

    def test_an_existing_file_is_not_overwritten(self):
        first = run(WORK / "base.mp4", vc.Options(output_name="same"), WORK / "named2")[1]
        stamp = first.stat().st_mtime_ns
        _, second, log = run(WORK / "base.mp4", vc.Options(output_name="same"), WORK / "named2")
        self.assertEqual((first.name, second.name), ("same.mp4", "same (1).mp4"))
        self.assertEqual(first.stat().st_mtime_ns, stamp)
        self.assertIn("already exists", log)

    def test_works_with_crop_and_without_ads(self):
        _, out, _ = run(WORK / "margins.mp4", vc.Options(crop_left=80, crop_right=80,
                                                         output_name="cropped clip",
                                                         preset="ultrafast"), WORK / "named3")
        self.assertEqual((out.name, size(out)), ("cropped clip.mp4", (480, 360)))

    def test_survives_the_saved_batch(self):
        from dataclasses import asdict
        saved = json.loads(json.dumps(asdict(vc.Options(output_name="x y"))))
        self.assertEqual(vc.Options(**saved).output_name, "x y")


class Options(unittest.TestCase):
    def test_dry_run_writes_nothing(self):
        out = WORK / "dry"
        kind, detail, log = run(WORK / "base.mp4", vc.Options(dry_run=True), out)
        self.assertEqual((kind, detail), ("planned", None))
        self.assertFalse(out.exists())
        self.assertIn("removing 6.0s", log)

    def test_keep_ads_with_nothing_else_does_nothing(self):
        kind, _, _ = run(WORK / "base.mp4", vc.Options(remove_ads=False, dry_run=True))
        self.assertEqual(kind, "skipped")

    def test_file_without_ads_is_skipped(self):
        kind, _, log = run(WORK / "margins.mp4")
        self.assertEqual(kind, "skipped")
        self.assertIn("no advertisement chapters", log)

    def test_keyframe_cuts_do_not_re_encode(self):
        kind, out, _ = run(WORK / "base.mp4", vc.Options(exact=False), WORK / "kf")
        self.assertEqual(kind, "done")
        self.assertAlmostEqual(duration(out), 34.0, delta=1.6)     # lands on keyframes

    def test_skip_start_cuts_at_a_keyframe(self):
        _, out, _ = run(WORK / "base.mp4", vc.Options(skip_start=5), WORK / "skip")
        self.assertAlmostEqual(duration(out), 34.0 - 6.0, delta=1.6)

    def test_crop_pixels(self):
        _, out, _ = run(WORK / "base.mp4",
                        vc.Options(crop_left=80, crop_right=80, crop_top=20, crop_bottom=20),
                        WORK / "crop")
        self.assertEqual(size(out), (480, 320))
        self.assertAlmostEqual(duration(out), 34.0, delta=0.1)
        self.assertEqual(len(frame_times(out)), FRAMES)

    def test_max_height_scales_down_only(self):
        _, out, _ = run(WORK / "base.mp4", vc.Options(max_height=180), WORK / "scale")
        self.assertEqual(size(out), (320, 180))
        _, big, _ = run(WORK / "base.mp4", vc.Options(max_height=1080), WORK / "scale2")
        self.assertEqual(size(big), (640, 360))

    def test_whole_video_re_encode_with_quality(self):
        _, out, _ = run(WORK / "margins.mp4", vc.Options(reencode=True, quality=30,
                                                         preset="ultrafast"), WORK / "re")
        self.assertEqual(len(frame_times(out)), 240)
        self.assertLess(out.stat().st_size, (WORK / "margins.mp4").stat().st_size)

    @unittest.skipUnless(has_encoder("libx265"), "no libx265")
    def test_h265(self):
        _, out, _ = run(WORK / "base.mp4", vc.Options(codec="h265", preset="ultrafast"),
                        WORK / "h265")
        self.assertIn(("video", "hevc"), codecs(out))
        self.assertEqual(probe(out, "stream=codec_tag_string", "v:0")[0]["codec_tag_string"],
                         "hvc1")
        self.assertAlmostEqual(duration(out), 34.0, delta=0.1)


class AutoCrop(unittest.TestCase):
    def test_finds_static_margins(self):
        v = vc.probe_video(WORK / "margins.mp4")
        found = vc.detect_crop(WORK / "margins.mp4", v, [(0.0, 8.0)])
        self.assertEqual(found, (80, 80, 0, 0))

    def test_relative_path(self):
        # ffmpeg runs in a temporary folder inside; a relative path used to find nothing
        v = vc.probe_video(WORK / "margins.mp4")
        old = os.getcwd()
        os.chdir(WORK)
        try:
            found = vc.detect_crop("margins.mp4", v, [(0.0, 8.0)])
        finally:
            os.chdir(old)
        self.assertEqual(found, (80, 80, 0, 0))

    def test_unreadable_video_says_so(self):
        v = vc.probe_video(WORK / "margins.mp4")
        said = []
        self.assertEqual(vc.detect_crop(WORK / "nope.mp4", v, [(0.0, 8.0)], log=said.append),
                         (0, 0, 0, 0))
        self.assertTrue(said)

    def test_picture_that_fills_the_frame_is_not_cropped(self):
        v = vc.probe_video(WORK / "full.mp4")
        self.assertEqual(vc.detect_crop(WORK / "full.mp4", v, [(0.0, 4.0)]), (0, 0, 0, 0))

    def test_conversion_applies_it(self):
        _, out, log = run(WORK / "margins.mp4", vc.Options(auto_crop=True, preset="ultrafast"),
                          WORK / "auto")
        self.assertEqual(size(out), (480, 360))
        self.assertIn("left 80, right 80", log)

    @unittest.skipUnless((SAMPLES / "Christmas Everyday.mp4").exists(), "sample not present")
    def test_screen_capture_sample(self):
        old = os.getcwd()
        os.chdir(ROOT)
        try:
            _, _, log = run(Path("private_samples/Christmas Everyday.mp4"),
                            vc.Options(auto_crop=True, dry_run=True))
        finally:
            os.chdir(old)
        self.assertIn("left 80, right 80, top 0, bottom 0", log)


class Mkv(unittest.TestCase):
    def check(self, name, audio):
        kind, out, log = run(WORK / name, vc.Options(), WORK / "mkv")
        self.assertEqual(kind, "done", log)
        self.assertEqual(out.suffix, ".mp4")
        self.assertAlmostEqual(duration(out), 34.0, delta=0.1)
        self.assertEqual(len(frame_times(out)), FRAMES)
        self.assertIn(("audio", audio), codecs(out))
        self.assertGreater(psnr_frames(out, 600, WORK / "base.mp4", 780), 30)   # 20 s <- 26 s
        return out, log

    def test_aac(self):
        out, _ = self.check("aac.mkv", "aac")
        self.assertEqual([t for _, _, t in chapters(out) if t in ("Intro", "Main")],
                         ["Intro", "Main"])

    def test_ac3_is_copied(self):
        self.check("ac3.mkv", "ac3")

    @unittest.skipUnless(has_encoder("flac"), "no flac encoder")
    def test_flac_is_converted_to_aac(self):
        _, log = self.check("flac.mkv", "aac")
        self.assertIn("converting it to AAC", log)

    @unittest.skipUnless(has_encoder("libvpx-vp9"), "no libvpx-vp9")
    def test_vp9_is_re_encoded_as_h264(self):
        out, log = self.check("vp9.mkv", "aac")
        self.assertIn(("video", "h264"), codecs(out))
        self.assertIn("re-encoding the whole video", log)

    def test_same_pictures_as_the_mp4(self):
        mkv = run(WORK / "aac.mkv", vc.Options(), WORK / "cmp")[1]
        mp4 = run(WORK / "base.mp4", vc.Options(), WORK / "cmp")[1]
        for n in (0, 30, 299, 300, 750, 1019):          # compared frame by frame
            self.assertGreater(psnr_frames(mkv, n, mp4, n), 40, f"frame {n}")


class Subtitles(unittest.TestCase):
    def test_cues_are_cut_and_moved(self):
        _, out, _ = run(WORK / "subs.mp4", vc.Options(subtitles=True), WORK / "sub")
        text = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-map", "0:s:0",
                               "-f", "srt", "-"], capture_output=True, text=True,
                              check=True).stdout
        cues = [(round(a, 1), round(b, 1), t) for a, b, t in vc.parse_srt(text)]
        self.assertEqual(cues, [(2.0, 4.0, "before"), (14.0, 16.0, "after")])

    @staticmethod
    def sub_tracks(path):
        return [(t["lang"], t["title"], t["flags"]) for t in vc.subtitle_streams(path)]

    EXPECTED = [("eng", "English", ["default"]), ("spa", "Español (forzado)", ["forced"]),
                ("eng", "English SDH", ["hearing_impaired"])]

    def test_names_and_flags_are_kept(self):
        _, out, log = run(WORK / "subflags.mkv", vc.Options(subtitles=True), WORK / "flags")
        self.assertEqual(self.sub_tracks(out), self.EXPECTED)
        self.assertIn('"Español (forzado)" [forced]', log)

    def test_cues_of_every_track_are_cut(self):
        _, out, _ = run(WORK / "subflags.mkv", vc.Options(subtitles=True), WORK / "flags2")
        text = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-map", "0:s:1",
                               "-f", "srt", "-"], capture_output=True, text=True,
                              check=True).stdout
        self.assertEqual([(round(a), round(b), t) for a, b, t in vc.parse_srt(text)],
                         [(3, 5, "hola"), (14, 16, "despues")])

    def test_names_survive_cutting_the_result_again(self):
        _, first, _ = run(WORK / "subflags.mkv", vc.Options(subtitles=True), WORK / "flags3")
        _, again, _ = run(first, vc.Options(subtitles=True, reencode=True, preset="ultrafast"),
                          WORK / "flags4")
        self.assertEqual(self.sub_tracks(again), self.EXPECTED)

    def test_picture_tracks_are_named_in_the_log(self):
        fake = [{"index": 3, "codec": "dvd_subtitle", "lang": "spa", "title": "", "flags": []},
                {"index": 4, "codec": "hdmv_pgs_subtitle", "lang": "eng", "title": "",
                 "flags": ["forced"]}]
        old, vc.subtitle_streams = vc.subtitle_streams, lambda path: fake
        self.addCleanup(setattr, vc, "subtitle_streams", old)
        lines = []
        self.assertEqual(vc.build_subtitles(WORK / "base.mp4", [(0, 10)], WORK, lines.append), [])
        self.assertEqual(len(lines), 2)
        self.assertIn("track 3 (spa) is picture-based (dvd_subtitle)", lines[0])

    def test_generic_handler_names_are_not_titles(self):
        # an MP4 made by ffmpeg calls every subtitle track "SubtitleHandler"
        self.assertEqual([t["title"] for t in vc.subtitle_streams(WORK / "subs.mp4")], [""])

    def test_left_out_by_default(self):
        _, out, _ = run(WORK / "subs.mp4", vc.Options(), WORK / "nosub")
        self.assertNotIn("subtitle", [c[0] for c in codecs(out)])


class MkvOutput(unittest.TestCase):
    """Matroska output: DTS audio and picture subtitles (DVD, Blu-ray) carried over."""
    SHOWN = [(2, 4), (8, 9), (10, 11), (14, 16), (24, 26)]        # PGS captions, as the video plays

    @classmethod
    def setUpClass(cls):
        if not (WORK / "picsubs.mkv").exists():
            raise unittest.SkipTest("could not make the picture-subtitle test file")
        cls.kind, cls.out, cls.log = run(
            WORK / "picsubs.mkv", vc.Options(subtitles=True, format="mkv"), WORK / "mkv-out")

    @staticmethod
    def packet_times(path, k):
        return [float(x) for x in subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", f"s:{k}", "-show_packets",
             "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, check=True).stdout.split()]

    @staticmethod
    def visible(path, k, length=34):
        """When the caption box is on screen, as [(start, end)]: the track is drawn over a
        black picture and the box's area measured."""
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=black:s=640x360:r=10:d={length}",
             "-i", str(path), "-filter_complex",
             f"[0:v][1:s:{k}]overlay=shortest=0,crop=200:40:40:280,format=gray,scale=1:1",
             "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
        spans = []
        for i, value in enumerate(raw):
            if value > 100:
                if spans and abs(spans[-1][1] - i / 10) < 1e-6:
                    spans[-1][1] = (i + 1) / 10
                else:
                    spans.append([i / 10, (i + 1) / 10])
        return spans

    def test_result_is_an_mkv_with_both_tracks(self):
        self.assertEqual(self.kind, "done")
        self.assertEqual(self.out.suffix, ".mkv")
        self.assertEqual([c[1] for c in codecs(self.out)][:2], ["h264", "aac"])
        subs = [s for s in probe(self.out, "stream=codec_name:stream_tags=language,title"
                                 ":stream_disposition=default,forced", "s")]
        self.assertEqual([s["codec_name"] for s in subs], ["hdmv_pgs_subtitle", "dvd_subtitle"])
        self.assertEqual([s["tags"]["language"] for s in subs], ["eng", "spa"])
        self.assertEqual([s["tags"]["title"] for s in subs], ["English PGS", "Spanish DVD"])
        self.assertEqual([s["disposition"]["default"] for s in subs], [1, 0])
        self.assertEqual([s["disposition"]["forced"] for s in subs], [0, 1])
        self.assertAlmostEqual(duration(self.out), 34.0, delta=0.1)

    def test_picture_packets_are_cut_and_moved(self):
        pgs = self.packet_times(self.out, 0)
        want = [2, 4, 8, 9, 10, 11, 14, 16, 24, 26]       # 10 = the caption that spans the cut
        self.assertEqual(len(pgs), len(want))
        for got, expected in zip(pgs, want):
            self.assertAlmostEqual(got, expected, delta=0.002)
        dvd = self.packet_times(self.out, 1)
        for got, expected in zip(dvd, [2, 8, 14, 24]):
            self.assertAlmostEqual(got, expected, delta=0.002)
        self.assertEqual(len(dvd), 4)

    def test_captions_appear_when_they_should(self):
        spans = self.visible(self.out, 0)
        self.assertEqual(len(spans), len(self.SHOWN), spans)
        for (a, b), (ea, eb) in zip(spans, self.SHOWN):
            self.assertAlmostEqual(a, ea, delta=0.15)
            self.assertAlmostEqual(b, eb, delta=0.15)

    def test_no_caption_is_left_on_screen_by_a_cut(self):
        # (11, 12) is inside the ad and gone; of the (15, 17) caption only the part after the
        # ad (10 to 11 in the output) is left, and nothing may show from 11 to 14
        for a, b in self.visible(self.out, 0):
            self.assertFalse(b > 11.2 and a < 13.8, (a, b))

    def test_an_mp4_says_how_to_keep_them(self):
        kind, out, log = run(WORK / "picsubs.mkv", vc.Options(subtitles=True, format="mp4"),
                             WORK / "mp4-out")
        self.assertEqual((kind, out.suffix), ("done", ".mp4"))
        self.assertIn("choose MKV output to keep it", log)
        self.assertEqual(probe(out, "stream=codec_name", "s"), [])

    def test_whole_video_reencode_keeps_frames_and_captions(self):
        kind, out, _ = run(WORK / "picsubs.mkv", vc.Options(
            subtitles=True, format="mkv", reencode=True, preset="ultrafast", output_name="re"),
            WORK / "mkv-re")
        self.assertEqual(kind, "done")
        self.assertEqual(len(frame_times(out)), FRAMES)
        self.assertEqual(self.packet_times(out, 0), self.packet_times(self.out, 0))

    def test_a_trimmed_start_shows_the_caption_that_was_on_screen(self):
        kind, out, _ = run(WORK / "picsubs.mkv", vc.Options(
            remove_ads=False, skip_start=16.5, subtitles=True, format="mkv", output_name="trim"),
            WORK / "mkv-trim")
        self.assertEqual(kind, "done")
        times = self.packet_times(out, 0)
        # the (15, 17) caption is on screen when the video starts: shown again at 0, cleared
        # where it ended
        self.assertAlmostEqual(times[0], 0.0, delta=0.002)
        self.assertAlmostEqual(times[1], 17 - (40 - duration(out)), delta=0.2)

    def test_dts_is_copied_into_an_mkv_but_not_an_mp4(self):
        if not (WORK / "dts.mkv").exists():
            self.skipTest("this ffmpeg has no DTS encoder")
        _, mkv, log = run(WORK / "dts.mkv", vc.Options(format="mkv", skip_start=3,
                                                       output_name="dts"), WORK / "dts-out")
        self.assertEqual(probe(mkv, "stream=codec_name", "a")[0]["codec_name"], "dts")
        self.assertNotIn("converting it to AAC", log)
        _, mp4, log = run(WORK / "dts.mkv", vc.Options(format="mp4", skip_start=3,
                                                       output_name="dts"), WORK / "dts-out")
        self.assertEqual(probe(mp4, "stream=codec_name", "a")[0]["codec_name"], "aac")
        self.assertIn("converting it to AAC", log)

    def test_auto_follows_the_source(self):
        self.assertEqual(vc.output_format("auto", "a.mkv"), "mkv")
        self.assertEqual(vc.output_format("auto", "a.MKV"), "mkv")
        self.assertEqual(vc.output_format("auto", "a.mp4"), "mp4")
        self.assertEqual(vc.output_format("auto", "/dev/sr0", disc=True), "mp4")
        self.assertEqual(vc.output_format("auto", "disc.iso", disc=True, subtitles=True), "mkv")
        self.assertEqual(vc.output_format("mkv", "a.mp4"), "mkv")
        self.assertEqual(vc.output_format("mp4", "a.mkv"), "mp4")

    def test_names_can_end_in_either_extension(self):
        self.assertEqual(vc.clean_output_name("Movie.MKV"), "Movie")
        self.assertEqual(vc.clean_output_name("Movie.mp4"), "Movie")
        _, out, _ = run(WORK / "aac.mkv", vc.Options(format="auto", output_name="Named.mkv"),
                        WORK / "named-out")
        self.assertEqual(out.name, "Named.mkv")

    def test_format_on_the_command_line(self):
        r = subprocess.run([sys.executable, "-I", str(ROOT / "video_cleanup.py"),
                            str(WORK / "base.mp4"), "--format", "avi"],
                           capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--format", r.stderr)


class PictureSubtitleCutting(unittest.TestCase):
    """The cutting rules, on packets made up for the purpose."""

    def block(self, shows, state=0x80):
        """A PGS display set the way Matroska stores it: segments without the PG header."""
        import struct
        pcs = struct.pack(">HHBHBBBB", 640, 360, 0x10, 0, state, 0, 0, 1 if shows else 0)
        pcs += struct.pack(">HBBHH", 0, 0, 0, 0, 0) if shows else b""
        data = bytes([0x16]) + len(pcs).to_bytes(2, "big") + pcs
        if shows:
            data += bytes([0x15, 0, 4, 0, 0, 0, 0xC0])
        return data + bytes([0x80, 0, 0])

    def test_a_caption_cut_off_by_the_end_of_a_range_is_cleared(self):
        packets = [(2.0, None, self.block(True)), (12.0, None, self.block(False))]
        out = vc.cut_picture_packets(packets, [(0, 10), (13, 20)], "hdmv_pgs_subtitle")
        self.assertEqual([round(t, 3) for t, _, _ in out], [2.0, 10.0])
        self.assertTrue(vc.pgs_info(out[0][2])[0])
        self.assertFalse(vc.pgs_info(out[1][2])[0], "the added packet clears the screen")

    def test_a_caption_on_screen_at_the_start_of_a_range_comes_back(self):
        packets = [(8.0, None, self.block(True)), (14.0, None, self.block(False))]
        out = vc.cut_picture_packets(packets, [(0, 5), (10, 20)], "hdmv_pgs_subtitle", base=1.0)
        self.assertEqual([round(t, 3) for t, _, _ in out], [6.0, 10.0])   # shown at 5+1, cleared 9+1
        self.assertEqual(out[0][2][3 + 7], 0x80, "shown as the start of a new epoch")

    def test_a_cleared_caption_does_not_come_back(self):
        packets = [(2.0, None, self.block(True)), (4.0, None, self.block(False))]
        out = vc.cut_picture_packets(packets, [(6, 10)], "hdmv_pgs_subtitle")
        self.assertEqual(out, [])

    def test_a_partial_update_is_not_shown_on_its_own(self):
        packets = [(2.0, None, self.block(True, state=0x00))]       # "normal": needs earlier data
        self.assertEqual(vc.cut_picture_packets(packets, [(5, 9)], "hdmv_pgs_subtitle"), [])

    def test_dvd_subtitles_are_kept_by_start_time_and_shortened_at_the_cut(self):
        packets = [(1.0, 2.0, b"a"), (9.0, 5.0, b"b"), (11.0, 1.0, b"c"), (20.0, None, b"d")]
        out = vc.cut_picture_packets(packets, [(0, 10), (15, 30)], "dvd_subtitle")
        self.assertEqual([(round(t, 3), d, x) for t, d, x in out],
                         [(1.0, 2.0, b"a"), (9.0, 1.0, b"b"), (15.0, None, b"d")])

    def test_the_small_matroska_file_reads_back(self):
        path = WORK / "roundtrip.mkv"
        vc.write_picture_mkv(path, "dvd_subtitle", b"size: 640x360\npalette: 000000\n",
                             [(1.0, 2.0, b"x" * 40), (3.5, None, b"y" * 20)], "fra")
        got = subprocess.run(["ffprobe", "-v", "error", "-show_packets", "-show_entries",
                              "packet=pts_time,size", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(got, ["1.000000,40", "3.500000,20"])
        self.assertEqual(probe(path, "stream=codec_name:stream_tags=language", "s")[0]
                         ["tags"]["language"], "fra")


class MarkedAds(unittest.TestCase):
    """Ad spans given with Options.marks replace the file's own ad chapters."""

    def out(self, name):
        return WORK / "marked" / name

    def test_marks_cut_where_they_say_and_leave_the_files_own_ad_in(self):
        kind, dst, _ = run(WORK / "base.mp4", vc.Options(marks=[[20, 26]]), self.out("a"))
        self.assertEqual(kind, "done")
        self.assertAlmostEqual(duration(dst), 34, delta=0.2)
        self.assertEqual([(round(a), round(b), t) for a, b, t in chapters(dst)],
                         [(0, 10, "Intro"), (10, 16, "Advertisement"), (16, 34, "Main")])

    def test_marks_equal_to_the_chapter_give_the_same_result(self):
        _, a, _ = run(WORK / "base.mp4", vc.Options(), self.out("b1"))
        _, b, _ = run(WORK / "base.mp4", vc.Options(marks=[[10, 16]]), self.out("b2"))
        self.assertAlmostEqual(duration(a), duration(b), delta=0.1)
        self.assertEqual([t for _, _, t in chapters(a)], [t for _, _, t in chapters(b)])

    def test_a_file_without_chapters_can_be_cut_and_gets_none(self):
        kind, dst, _ = run(WORK / "full.mp4", vc.Options(marks=[[1, 2]]), self.out("c"))
        self.assertEqual(kind, "done")
        self.assertAlmostEqual(duration(dst), 3, delta=0.2)
        self.assertEqual(chapters(dst), [])

    def test_no_marks_means_nothing_is_removed(self):
        kind, why, _ = run(WORK / "base.mp4", vc.Options(marks=[]), self.out("d"))
        self.assertEqual((kind, why), ("skipped", "no ads marked"))

    def test_marks_are_ignored_when_ads_are_kept(self):
        kind, why, _ = run(WORK / "base.mp4", vc.Options(remove_ads=False, marks=[[20, 26]]),
                           self.out("e"))
        self.assertEqual((kind, why), ("skipped", "nothing to do"))

    def test_overlapping_and_out_of_range_spans_are_tidied(self):
        self.assertEqual(vc.clean_marks([[30, 45], [-3, 2], [1, 5], [10, 10.01]], 40),
                         [[0.0, 5.0], [30.0, 40.0]])


class FindingBreaks(unittest.TestCase):
    """Looking through a whole file for ad breaks."""

    def test_a_stretch_of_fast_cuts_between_two_seams_is_found(self):
        steps = []
        breaks = vc.detect_breaks(WORK / "adbreak.mp4", 80.0, progress=steps.append)
        self.assertEqual(len(breaks), 1, breaks)
        self.assertAlmostEqual(breaks[0][0], 20.0, delta=0.6)
        self.assertAlmostEqual(breaks[0][1], 40.0, delta=0.6)
        self.assertTrue(steps and steps[-1] > 0.9)

    def test_a_calm_film_has_no_breaks(self):
        self.assertEqual(vc.detect_breaks(WORK / "seams.mp4", 40.0), [])

    def test_the_scan_can_be_stopped(self):
        stop = threading.Event()
        stop.set()
        with self.assertRaises(vc.Cancelled):
            vc.scan_file(WORK / "adbreak.mp4", 80.0, stop=stop)

    def test_the_rule_on_made_up_measurements(self):
        film_cuts = [i * 10.0 for i in range(1, 60)]                 # a cut every 10 s
        ad_cuts = [200 + i * 1.5 for i in range(40)]                 # a cut every 1.5 s
        seams = [(199.5, 200.5), (260.0, 261.0)]
        self.assertEqual(vc.find_breaks(seams, sorted(film_cuts + ad_cuts), 600.0),
                         [[200.0, 260.5]])
        self.assertEqual(vc.find_breaks(seams, film_cuts, 600.0), [], "no fast cuts, no break")
        self.assertEqual(vc.find_breaks([(100, 101)], film_cuts + [100 + i * 1.5 for i in range(6)],
                                        600.0), [], "a short flurry is not a break")
        self.assertEqual(vc.find_breaks([], [], 0), [])

    def test_a_short_film_stretch_between_two_ad_stretches_is_taken_in(self):
        fast = lambda a, b: [a + i * 1.5 for i in range(int((b - a) / 1.5))]    # noqa: E731
        cuts = fast(100, 160) + fast(190, 250)           # 30 s of calm between the two
        seams = [(99.5, 100.5), (159.5, 160.5), (189.5, 190.5), (249.5, 250.5)]
        self.assertEqual(vc.find_breaks(seams, cuts, 600.0), [[100.0, 250.0]])

    def test_the_command_line_prints_cut_options_and_cut_uses_them(self):
        r = subprocess.run([sys.executable, "-I", str(ROOT / "video_cleanup.py"), "--detect",
                            "adbreak.mp4"], capture_output=True, text=True, cwd=WORK)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("1 likely ad break (20 s)", r.stdout)
        self.assertRegex(r.stdout, r"--cut 20\.\d-40\.\d")
        r = subprocess.run([sys.executable, "-I", str(ROOT / "video_cleanup.py"), "--cut", "20-40",
                            "-o", "cli-cut", "--preset", "ultrafast", "adbreak.mp4"],
                           capture_output=True, text=True, cwd=WORK)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertAlmostEqual(duration(WORK / "cli-cut" / "adbreak (no ads).mp4"), 60, delta=0.3)

    def test_cut_wants_one_file_and_a_sensible_span(self):
        for args in (["--cut", "5-3", "adbreak.mp4"], ["--cut", "abc", "adbreak.mp4"],
                     ["--cut", "1-2", "adbreak.mp4", "base.mp4"]):
            r = subprocess.run([sys.executable, "-I", str(ROOT / "video_cleanup.py"), *args],
                               capture_output=True, text=True, cwd=WORK)
            self.assertNotEqual(r.returncode, 0, args)

    def test_times_are_read_and_shown(self):
        self.assertEqual(vc.cut_span("16:50-19:06.5"), [1010.0, 1146.5])
        self.assertEqual([vc.format_time(t) for t in (0, 83.5, 3723.55)],
                         ["0:00:00.0", "0:01:23.5", "1:02:03.6"])
        for bad in ("", "x", "1::2", "-3", "1:2:3:4"):
            with self.assertRaises(ValueError):
                vc.parse_time(bad)


def melody(seed, seconds):
    """An ffmpeg audio source: a note of a pitch picked by the seed every third of a second.
    The same seed gives the same sound, a different seed a different one."""
    n = "floor(t*3)"
    semi = f"mod({n}*{n}*{3 + seed}+{n}*{7 + 2 * seed}+{seed},23)"
    return f"aevalsrc=exprs='0.3*sin(2*PI*t*(196*pow(2,({semi})/12)))':s=44100:d={seconds}"


def melody_file(path, parts, *encode):
    """A file with the sounds of (seed, seconds) parts one after the other."""
    ins = []
    for seed, seconds in parts:
        ins += ["-f", "lavfi", "-i", melody(seed, seconds)]
    n = len(parts)
    ff(*ins, "-f", "lavfi", "-i", f"color=c=black:s=64x64:r=5:d={sum(s for _, s in parts)}",
       "-filter_complex", "".join(f"[{i}:a]" for i in range(n)) + f"concat=n={n}:v=0:a=1[a]",
       "-map", "[a]", "-map", f"{n}:v", "-c:v", "libx264", "-preset", "ultrafast", *encode,
       str(path))


def ensure_melodies():
    """Files for the tests of remembered ads (made once). Ads 2 and 3 are in ads1 and ads2
    (ads2 is re-encoded smaller); the films (seeds 10 and up) never repeat. ads2_marked has
    chapters marking only its first ad."""
    if (WORK / "ads2_marked.mp4").exists():
        return
    melody_file(WORK / "ads1.mp4", [(10, 60), (2, 20), (11, 60), (3, 20), (12, 40)],
                "-c:a", "aac", "-b:a", "128k")
    melody_file(WORK / "ads2.mp4", [(20, 50), (3, 20), (21, 50), (2, 20), (22, 30)],
                "-c:a", "aac", "-b:a", "48k", "-ar", "22050", "-ac", "1")
    melody_file(WORK / "ads3.mp4", [(30, 60), (31, 20), (32, 60)], "-c:a", "aac")
    meta = WORK / "meta_ads2.txt"
    meta.write_text(";FFMETADATA1\n"
                    "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=50000\ntitle=Show\n"
                    "[CHAPTER]\nTIMEBASE=1/1000\nSTART=50000\nEND=70000\ntitle=Advertisement\n"
                    "[CHAPTER]\nTIMEBASE=1/1000\nSTART=70000\nEND=170000\ntitle=Show\n")
    ff("-i", str(WORK / "ads2.mp4"), "-i", str(meta), "-map", "0", "-map_metadata", "1",
       "-map_chapters", "1", "-c", "copy", str(WORK / "ads2_marked.mp4"))


class KnownAds(unittest.TestCase):
    """Ads remembered from one file are recognised in another, even re-encoded."""

    @classmethod
    def setUpClass(cls):
        ensure_melodies()

    def setUp(self):
        self.lib = WORK / f"ads-{self._testMethodName}.json"

    def test_a_remembered_ad_is_found_in_a_re_encoded_file_and_the_film_is_not(self):
        self.assertEqual(vc.learn_ads(WORK / "ads1.mp4", [[60, 80], [140, 160]], self.lib), (2, 0))
        known = vc.find_known(WORK / "ads2.mp4", vc.load_ads(self.lib))
        self.assertEqual(len(known), 2, known)
        for (a, b), (ta, tb) in zip(known, [(50, 70), (120, 140)]):
            self.assertGreaterEqual(a, ta - 0.3, "never starts inside the film")
            self.assertLessEqual(b, tb + 0.3, "never ends inside the film")
            self.assertGreater(b - a, 16, "most of the ad is found")

    def test_an_unrelated_file_has_no_known_ads(self):
        vc.learn_ads(WORK / "ads1.mp4", [[60, 80], [140, 160]], self.lib)
        self.assertEqual(vc.find_known(WORK / "ads3.mp4", vc.load_ads(self.lib)), [])

    def test_an_ad_already_known_is_counted_not_stored_again(self):
        vc.learn_ads(WORK / "ads1.mp4", [[60, 80]], self.lib)
        self.assertEqual(vc.learn_ads(WORK / "ads2.mp4", [[120, 140]], self.lib), (0, 1))
        entries = vc.load_ads(self.lib)
        self.assertEqual((len(entries), entries[0]["seen"]), (1, 2))

    def test_an_empty_library_means_the_file_is_not_even_read(self):
        self.assertEqual(vc.find_known(WORK / "does-not-exist.mp4", []), [])
        self.assertEqual(vc.load_ads(WORK / "no-such-library.json"), [])

    def test_a_damaged_library_is_an_empty_one(self):
        self.lib.write_text("{not json")
        self.assertEqual(vc.load_ads(self.lib), [])
        self.lib.write_text('{"ads": [{"fp": "@@@", "seconds": 1}]}')
        self.assertEqual(vc.load_ads(self.lib), [])

    def test_the_library_round_trips(self):
        entries = [{"fp": [1, 2, 4294967295], "seconds": 0.4, "added": "2026-01-02", "seen": 3}]
        vc.save_ads(entries, self.lib)
        self.assertEqual(vc.load_ads(self.lib), entries)
        self.assertFalse(self.lib.with_name(self.lib.name + ".tmp").exists())

    def test_breaks_grow_to_cover_known_ads_and_new_ones_are_added(self):
        self.assertEqual(vc.combine_breaks([[100, 150]], [[140, 170], [300, 320], [500, 503]]),
                         [[100.0, 170.0], [300.0, 320.0]])
        self.assertEqual(vc.combine_breaks([], []), [])
        self.assertEqual(vc.combine_breaks([[10, 20]], []), [[10.0, 20.0]])

    def test_the_command_line_remembers_and_recognises(self):
        def cli(*args):
            return subprocess.run([sys.executable, "-I", str(ROOT / "video_cleanup.py"),
                                   "--ads-library", str(self.lib), *args],
                                  capture_output=True, text=True, cwd=WORK)
        r = cli("--recognise", "ads2.mp4")
        self.assertIn("no ads are remembered yet", r.stdout)
        r = cli("--cut", "60-80", "--cut", "140-160", "--remember-ads", "-o", "cli-ads",
                "--preset", "ultrafast", "ads1.mp4")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("remembered 2 new ad stretches", r.stdout)
        r = cli("--recognise", "ads2.mp4", "ads3.mp4")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ads2.mp4: 2 stretches of ads seen before", r.stdout)
        self.assertIn("ads3.mp4: no ads seen before", r.stdout)

    def test_marks_the_picture_does_not_confirm_are_not_remembered(self):
        r = subprocess.run([sys.executable, "-I", str(ROOT / "video_cleanup.py"),
                            "--ads-library", str(self.lib), "--remember-ads", "-o", "cli-ads2",
                            "--preset", "ultrafast", "base.mp4"],
                           capture_output=True, text=True, cwd=WORK)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ads not remembered", r.stdout)
        self.assertFalse(self.lib.exists())


class MarkCheck(unittest.TestCase):
    """Comparing the ad marks with the picture and sound around them."""

    def check(self, name):
        chs, dur = vc.get_chapters(WORK / name)
        return vc.check_marks(WORK / name, chs, lambda t: t == "Advertisement", dur)

    def test_marks_at_black_silent_seams_are_confirmed(self):
        result = self.check("seams.mp4")
        self.assertEqual([(m["kind"], m["state"]) for m in result],
                         [("start", "ok"), ("end", "ok")])
        self.assertEqual(vc.marks_summary(result), ("ok", "marks confirmed"))

    def test_a_mark_away_from_the_seam_is_flagged_with_the_seam_it_missed(self):
        result = self.check("seams_early.mp4")
        self.assertEqual([m["state"] for m in result], ["off", "ok"])
        mid = sum(result[0]["seam"]) / 2
        self.assertAlmostEqual(mid, 10.0, delta=0.6)
        self.assertEqual(vc.marks_summary(result), ("check", "check 1 of 2 marks"))
        self.assertIn("+4.0 s", vc.describe_mark(result[0]))

    def test_a_file_without_seams_is_unverified_not_wrong(self):
        result = self.check("base.mp4")
        self.assertEqual({m["state"] for m in result}, {"none"})
        self.assertEqual(vc.marks_summary(result)[0], "unverified")

    def test_no_marks_means_nothing_to_check(self):
        self.assertEqual(vc.marks_summary(vc.check_marks(WORK / "full.mp4", [], lambda t: False, 4)),
                         ("none", "no ad marks"))

    def test_a_file_without_sound_is_judged_by_black_frames(self):
        silent = WORK / "seams_mute.mp4"
        ff("-i", str(WORK / "seams.mp4"), "-an", "-c:v", "copy", str(silent))
        self.assertEqual(len(vc.find_seams(silent, 0, 40)), 2)

    def test_the_command_line_reports_and_cuts_nothing(self):
        before = set(WORK.glob("*"))
        r = subprocess.run([sys.executable, "-I", str(ROOT / "video_cleanup.py"),
                            "--check-marks", "seams_early.mp4"],
                           capture_output=True, text=True, cwd=WORK)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("seams_early.mp4: check 1 of 2 marks", r.stdout)
        self.assertIn("ad starts: the seam is +4.0 s", r.stdout)
        self.assertIn("ad ends: confirmed", r.stdout)
        self.assertEqual(set(WORK.glob("*")), before)


class Helpers(unittest.TestCase):
    def test_ad_pattern(self):
        rx = re.compile(vc.DEFAULT_PATTERN, re.I)
        for yes in ("Ad", "ads", "Advert", "Advertisement", " ADVERTISING ", "adverts"):
            self.assertTrue(rx.search(yes), yes)
        for no in ("Adventure", "Add", "Intro", "Bad", "Ad break", "Chapter 3", ""):
            self.assertFalse(rx.search(no), no)

    def test_keep_ranges_merge_neighbours(self):
        ch = [(0, 10, "a"), (10, 20, "b"), (20, 30, "Ad"), (30, 40, "c")]
        self.assertEqual(vc.keep_ranges(ch, lambda t: t == "Ad", 40), [(0, 20), (30, 40)])
        self.assertEqual(vc.keep_ranges([], lambda t: False, 12.5), [(0.0, 12.5)])

    def test_retime_chapters_joins_a_chapter_split_by_an_ad(self):
        ch = [(0, 10, "Show"), (10, 16, "Ad"), (16, 40, "Show")]
        out = vc.retime_chapters(ch, [(0, 10), (16, 40)], lambda t: t == "Ad")
        self.assertEqual(out, [(0, 34, "Show")])

    def test_clip_ranges_drops_slivers(self):
        self.assertEqual(vc.clip_ranges([(0, 10), (20, 30)], 5, 21), [(5, 10), (20, 21)])
        self.assertEqual(vc.clip_ranges([(0, 10), (20, 30)], 5, 20.01), [(5, 10)])

    def test_subtitle_retiming(self):
        cues = [(2, 4, "a"), (11, 14, "ad"), (15, 18, "straddles"), (20, 22, "b")]
        out = vc.retime_cues(cues, [(0, 10), (16, 40)], 0)
        self.assertEqual([(round(a, 2), round(b, 2), t) for a, b, t in out],
                         [(2, 4, "a"), (10, 12, "straddles"), (14, 16, "b")])

    def test_srt_round_trip(self):
        self.assertEqual(vc.fmt_ts(3661.5), "01:01:01,500")
        cues = vc.parse_srt("1\n00:00:01,000 --> 00:00:02,500\nhello\nworld\n\n")
        self.assertEqual(cues, [(1.0, 2.5, "hello\nworld")])

    def test_crop_filter_rounds_to_even(self):
        notes = []
        o = vc.Options(crop_left=3, crop_right=4, crop_top=0, crop_bottom=0)
        text, dims = vc.crop_filter(o, {"width": 640, "height": 360}, notes.append)
        self.assertEqual((text, dims), ("crop=634:360:2:0", (634, 360)))
        self.assertTrue(notes)

    def test_crop_filter_refuses_nothing_left(self):
        o = vc.Options(crop_left=320, crop_right=320)
        with self.assertRaises(vc.ProcessingError):
            vc.crop_filter(o, {"width": 640, "height": 360}, print)

    def test_default_quality(self):
        self.assertEqual(vc.default_crf(True, "h264"), 18)
        self.assertEqual(vc.default_crf(False, "h264"), 14)
        self.assertEqual(vc.default_crf(True, "h265"), 22)

    def test_audio_plan(self):
        notes = []
        args, final = vc.audio_args([("aac", 2), ("dts", 6), ("flac", 2)], notes.append)
        self.assertEqual(final, ["aac", "aac", "aac"])
        self.assertIn("-c:a:1", args)
        self.assertNotIn("-c:a:0", args)
        self.assertEqual(len(notes), 2)
        self.assertEqual(vc.audio_args([("ac3", 6), ("opus", 2)])[1], ["ac3", "opus"])

    def test_unique_path(self):
        d = Path(tempfile.mkdtemp(dir=WORK))
        (d / "x.mp4").write_bytes(b"")
        self.assertEqual(vc.unique_path(d / "y.mp4"), d / "y.mp4")
        self.assertEqual(vc.unique_path(d / "x.mp4"), d / "x (1).mp4")

    def test_gather_inputs_skips_our_own_outputs(self):
        d = Path(tempfile.mkdtemp(dir=WORK))
        for n in ("a.mp4", "b.mkv", "a (no ads).mp4", "notes.txt"):
            (d / n).write_bytes(b"")
        names = sorted(p.name for p, _ in vc.gather_inputs([d]))
        self.assertEqual(names, ["a.mp4", "b.mkv"])


class DvdHelpers(unittest.TestCase):
    TITLES = [{"title": 1, "duration": 9000.0}, {"title": 2, "duration": 60.0},
              {"title": 3, "duration": 3000.0}, {"title": 4, "error": "x"}]

    def test_pick_titles(self):
        self.assertEqual(vc.pick_titles(self.TITLES, "auto"), [1])
        self.assertEqual(vc.pick_titles(self.TITLES, "all"), [1, 3])
        self.assertEqual(vc.pick_titles(self.TITLES, "3,1"), [3, 1])
        with self.assertRaises(vc.ProcessingError):
            vc.pick_titles(self.TITLES, "4")
        with self.assertRaises(vc.ProcessingError):
            vc.pick_titles(self.TITLES, "9")

    def test_format_duration(self):
        self.assertEqual(vc.format_duration(12462.7), "3:27:43")
        self.assertEqual(vc.format_duration(59.6), "0:01:00")

    def test_what_counts_as_a_disc(self):
        d = Path(tempfile.mkdtemp(dir=WORK))
        (d / "VIDEO_TS").mkdir()
        (d / "film.iso").write_bytes(b"")
        (d / "film.mp4").write_bytes(b"")
        self.assertTrue(vc.is_dvd_source(d))
        self.assertTrue(vc.is_dvd_source(d / "VIDEO_TS"))
        self.assertTrue(vc.is_dvd_source(d / "film.iso"))
        self.assertFalse(vc.is_dvd_source(d / "film.mp4"))
        self.assertEqual(vc.dvd_root(d / "VIDEO_TS"), d)

    def test_names_and_output_folder(self):
        d = Path(tempfile.mkdtemp(dir=WORK))
        (d / "VIDEO_TS").mkdir()
        self.assertEqual(vc.dvd_name(d / "My Disc.iso"), "My Disc")
        self.assertEqual(vc.dvd_name(d), d.name)
        self.assertEqual(vc.dvd_outdir(d / "My Disc.iso"), d)
        self.assertFalse(vc.is_drive(d / "My Disc.iso"))

    def fake_ffprobe(self, behaviour):
        """Replace vc._run with a fake ffprobe that answers for titles as `behaviour` says."""
        calls = []

        def fake(cmd, cwd=None, want_stderr=False, timeout=None):
            if "-demuxers" in cmd:                      # the check that ffmpeg can read DVDs
                return " D  dvdvideo         DVD-Video"
            title = int(cmd[cmd.index("-title") + 1])
            trim = "-trim" not in cmd
            calls.append((title, trim, "-dts_delta_threshold" in cmd))
            return behaviour(title, trim)
        old, vc._run = vc._run, fake
        self.addCleanup(setattr, vc, "_run", old)
        return calls

    @staticmethod
    def answer(duration):
        return json.dumps({"format": {"duration": str(duration)}, "chapters": [], "streams": [
            {"codec_type": "video", "codec_name": "mpeg2video", "width": 720, "height": 480,
             "r_frame_rate": "30000/1001"}]})

    def test_a_padding_title_is_retried_without_trimming(self):
        def behaviour(title, trim):
            if title == 3:
                raise vc.ProcessingError("Title 3 not found")
            if title == 1 and trim:
                raise vc.ProcessingError("ffprobe failed: Title 1, PGC 1 looks empty "
                                         "(may consist of padding cells)")
            return self.answer(0.5 if title == 1 else 1500)
        calls = self.fake_ffprobe(behaviour)
        titles = vc.dvd_scan("/dev/sr0")
        self.assertEqual([(t["title"], t["trim"]) for t in titles], [(1, False), (2, True)])
        self.assertEqual([c for c in calls if c[0] == 1], [(1, True, False), (1, False, False)])
        # ffprobe must never be given the ffmpeg-only timestamp option
        self.assertFalse(any(c[2] for c in calls))

    def test_one_unreadable_title_does_not_end_the_scan(self):
        def behaviour(title, trim):
            if title == 4:
                raise vc.ProcessingError("Title 4 not found")
            if title == 1:
                raise vc.ProcessingError("ffprobe failed: something else went wrong")
            return self.answer(1500)
        self.fake_ffprobe(behaviour)
        titles = vc.dvd_scan("/dev/sr0")
        self.assertEqual(len(titles), 3)
        self.assertIn("error", titles[0])
        self.assertEqual(vc.pick_titles(titles, "auto"), [2])

    def test_a_disc_with_nothing_readable_says_why(self):
        self.fake_ffprobe(lambda t, trim: (_ for _ in ()).throw(
            vc.ProcessingError("ffprobe failed: Invalid data found")))
        with self.assertRaises(vc.ProcessingError) as cm:
            vc.dvd_scan("/dev/sr0")
        self.assertIn("Invalid data found", str(cm.exception))
        self.assertIn("libdvdcss", str(cm.exception))

    def test_trim_option_in_the_input_arguments(self):
        self.assertNotIn("-trim", vc.dvd_in_args("x.iso", 2))
        args = vc.dvd_in_args("x.iso", 1, trim=False)
        self.assertEqual(args[args.index("-trim") + 1], "0")
        self.assertIn("-dts_delta_threshold", args)
        self.assertNotIn("-dts_delta_threshold", vc.dvd_in_args("x.iso", 1, threshold=False))

    def test_optical_drives_returns_a_list(self):
        for dev, label, has_disc in vc.optical_drives():
            self.assertIsInstance(has_disc, bool)

    @unittest.skipUnless((SAMPLES / "NKJV_52_WEEK.iso").exists(), "sample not present")
    def test_disc_image_sample(self):
        try:
            vc.check_dvd_support()
        except vc.DependencyError as e:
            self.skipTest(str(e))
        titles = vc.dvd_scan(SAMPLES / "NKJV_52_WEEK.iso")
        good = [t for t in titles if "error" not in t]
        self.assertGreaterEqual(len(good), 4)
        self.assertGreater(good[0]["duration"], 3 * 3600)
        self.assertEqual(vc.pick_titles(titles, "auto"), [1])
        lines = []
        self.assertEqual(vc.process_dvd(SAMPLES / "NKJV_52_WEEK.iso", 3, WORK / "dvd",
                                        vc.Options(dry_run=True), log=lines.append)[0],
                         "planned")
        self.assertTrue(any("slideshow" in x for x in lines))


class HardwareEncoding(unittest.TestCase):
    """The graphics card's encoder: choice logic everywhere, real encodes where one exists."""

    def test_off_never_uses_it(self):
        self.assertEqual(vc.pick_hardware("off", "h264", "yuv420p"), "")

    def test_choice_depends_on_what_works(self):
        real = vc.hardware_encoders
        self.addCleanup(setattr, vc, "hardware_encoders", real)
        notes = []
        vc.hardware_encoders = lambda: frozenset({"h264_nvenc"})
        self.assertEqual(vc.pick_hardware("auto", "h264", "yuv420p"), "nvenc")
        self.assertEqual(vc.pick_hardware("auto", "h265", "yuv420p", notes.append), "",
                         "no HEVC encoder here")
        self.assertEqual(notes, [], "auto stays quiet when it falls back")
        self.assertEqual(vc.pick_hardware("nvenc", "h265", "yuv420p", notes.append), "")
        self.assertIn("no working NVIDIA encoder", notes[0])
        notes.clear()
        self.assertEqual(vc.pick_hardware("nvenc", "h264", "yuv420p10le", notes.append), "")
        self.assertIn("yuv420p10le", notes[0])

    def test_quality_and_preset_are_translated(self):
        enc, crf, _ = vc.encoder_args({"pix_fmt": "yuv420p"}, True, None, "h264", "slow", hw="nvenc")
        self.assertEqual((enc[enc.index("-c:v") + 1], crf), ("h264_nvenc", 18))
        self.assertEqual(enc[enc.index("-cq") + 1], "22")
        self.assertEqual(enc[enc.index("-preset") + 1], "p6")
        enc, _, _ = vc.encoder_args({}, True, 22, "h265", None, hw="nvenc")
        self.assertEqual((enc[enc.index("-c:v") + 1], enc[enc.index("-cq") + 1]),
                         ("hevc_nvenc", "30"))
        enc, _, _ = vc.encoder_args({}, True, 50, "h264", None, hw="nvenc")
        self.assertEqual(enc[enc.index("-cq") + 1], "51", "capped at the encoder's maximum")

    def test_cuts_next_to_ads_never_use_it(self):
        enc, _, _ = vc.encoder_args({"pix_fmt": "yuv420p"}, False, None, "h264", None,
                                    keep_profile=True, hw="nvenc")
        self.assertEqual(enc[enc.index("-c:v") + 1], "libx264")

    def test_option_on_the_command_line(self):
        r = subprocess.run([sys.executable, "-I", str(ROOT / "video_cleanup.py"),
                            str(WORK / "base.mp4"), "--hardware", "bogus"],
                           capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--hardware", r.stderr)

    def test_real_encode_matches_the_cpu_result(self):
        if "h264_nvenc" not in vc.hardware_encoders():
            self.skipTest("no working NVIDIA encoder")
        out = WORK / "hw-out"
        _, cpu, _ = run(WORK / "base.mp4", vc.Options(reencode=True, output_name="cpu"), out)
        kind, gpu, log = run(WORK / "base.mp4", vc.Options(
            reencode=True, hardware="auto", output_name="gpu"), out)
        self.assertEqual(kind, "done")
        self.assertIn("NVIDIA NVENC", log)
        self.assertEqual(codecs(gpu), codecs(cpu))
        self.assertAlmostEqual(duration(gpu), duration(cpu), delta=0.05)
        self.assertEqual(len(frame_times(gpu)), len(frame_times(cpu)))
        # same pictures: the cut ad is source frames 300-479
        for n in (10, 400, 900):
            self.assertGreater(psnr_frames(gpu, n, cpu, n), 35)

    def test_a_failing_encoder_falls_back_to_the_cpu(self):
        real = vc.hardware_encoders
        self.addCleanup(setattr, vc, "hardware_encoders", real)
        vc.hardware_encoders = lambda: frozenset({"h264_nvenc"})
        self.addCleanup(vc.NVENC_PRESETS.update, vc.NVENC_PRESETS.copy())
        vc.NVENC_PRESETS["medium"] = "no-such-preset"       # makes the encoder refuse to start
        kind, out, log = run(WORK / "base.mp4", vc.Options(
            reencode=True, hardware="auto", output_name="fallback"), WORK / "hw-out")
        self.assertEqual(kind, "done")
        self.assertIn("trying again with the CPU encoder", log)
        self.assertEqual(len(frame_times(out)), FRAMES)


def picture_sound(path):
    """The video and audio streams only (chapters show up as a data track)."""
    return [c for c in codecs(path) if c[0] in ("video", "audio")]


class VideoWithoutSound(unittest.TestCase):
    def test_cut_and_reencode(self):
        silent = WORK / "silent.mp4"
        ff("-i", str(WORK / "base.mp4"), "-map", "0:v", "-c", "copy", str(silent))
        kind, out, _ = run(silent, vc.Options(skip_start=3, output_name="silent-cut"),
                           WORK / "silent-out")
        self.assertEqual((kind, picture_sound(out)), ("done", [("video", "h264")]))
        kind, out, _ = run(silent, vc.Options(reencode=True, skip_end=3,
                                              output_name="silent-all"), WORK / "silent-out")
        self.assertEqual((kind, picture_sound(out)), ("done", [("video", "h264")]))


class Cancelling(unittest.TestCase):
    def tearDown(self):
        vc.set_cancel(None)

    def run_and_cancel(self, wait):
        """Start a slow whole-video re-encode, cancel it after `wait` seconds."""
        import threading
        event, outdir = threading.Event(), Path(tempfile.mkdtemp(dir=WORK))
        vc.set_cancel(event)
        threading.Timer(wait, event.set).start()
        start = time.time()
        with self.assertRaises(vc.Cancelled):
            vc.process(WORK / "base.mp4", outdir,
                       vc.Options(reencode=True, preset="veryslow", quality=10,
                                  output_name="never"), log=lambda m: None)
        return time.time() - start, outdir

    def test_stops_quickly_and_keeps_nothing(self):
        took, outdir = self.run_and_cancel(1.5)
        self.assertLess(took, 8)
        self.assertEqual(list(outdir.iterdir()), [], "no partial file is left behind")

    def test_cancelling_before_starting_does_nothing_at_all(self):
        took, outdir = self.run_and_cancel(0)
        self.assertLess(took, 3)
        self.assertEqual(list(outdir.iterdir()), [])

    def test_a_cancel_is_not_mistaken_for_a_hardware_failure(self):
        real = vc.hardware_encoders
        if "h264_nvenc" not in real():          # without a card the encoder fails at once,
            self.skipTest("no working NVIDIA encoder")    # and the fallback is correct
        import threading
        event = threading.Event()
        vc.set_cancel(event)
        threading.Timer(1.0, event.set).start()
        lines = []
        with self.assertRaises(vc.Cancelled):
            vc.process(WORK / "base.mp4", Path(tempfile.mkdtemp(dir=WORK)),
                       vc.Options(reencode=True, hardware="auto", preset="veryslow"),
                       log=lines.append)
        self.assertFalse([l for l in lines if "trying again" in l])

    def test_off_by_default(self):
        kind, _, _ = run(WORK / "base.mp4", vc.Options(output_name="plain"), WORK / "plain-out")
        self.assertEqual(kind, "done")


class DiskSpace(unittest.TestCase):
    def fake_free(self, free):
        real = shutil.disk_usage
        self.addCleanup(setattr, shutil, "disk_usage", real)
        shutil.disk_usage = lambda path: type("U", (), {"free": free})()

    def test_sizes_read_well(self):
        self.assertEqual(vc.human_size(1_400_000_000), "1.4 GB")
        self.assertEqual(vc.human_size(850_000_000), "850 MB")
        self.assertEqual(vc.human_size(12_000), "12 kB")

    def test_enough_and_not_enough(self):
        self.fake_free(10_000_000)
        vc.check_space([(WORK, 5_000_000)])
        with self.assertRaises(vc.ProcessingError) as cm:
            vc.check_space([(WORK, 9_900_000)])
        self.assertIn("not enough free space", str(cm.exception))
        self.assertIn("10 MB free", str(cm.exception))

    def test_the_same_drive_is_counted_once_together(self):
        self.fake_free(10_000_000)
        vc.check_space([(WORK, 4_000_000)])
        with self.assertRaises(vc.ProcessingError):    # result + temp pieces on one drive
            vc.check_space([(WORK, 6_000_000), (tempfile.gettempdir(), 6_000_000)])

    def test_a_folder_that_does_not_exist_yet_uses_its_parent(self):
        self.fake_free(1_000)
        with self.assertRaises(vc.ProcessingError):
            vc.check_space([(WORK / "new" / "deeper", 5_000_000)])

    def test_a_file_is_refused_before_any_work(self):
        self.fake_free(1_000)
        with self.assertRaises(vc.ProcessingError) as cm:
            run(WORK / "base.mp4", vc.Options(output_name="nospace"), WORK / "nospace-out")
        self.assertIn("not enough free space", str(cm.exception))
        self.assertFalse(list((WORK / "nospace-out").glob("*.mp4")))

    def test_dry_run_does_not_check(self):
        self.fake_free(1_000)
        kind, _, _ = run(WORK / "base.mp4", vc.Options(dry_run=True))
        self.assertEqual(kind, "planned")


class JobDialogs(unittest.TestCase):
    """The window: click a waiting row, change its options and output name."""

    def setUp(self):
        try:
            import tkinter as tk
            from tkinter import messagebox
            import video_cleanup_gui as g
            self.root = tk.Tk()
        except Exception as e:                          # no tkinter or no display
            self.skipTest(f"no window available: {e}")
        self.g, self.tk = g, tk
        folder = Path(tempfile.mkdtemp(dir=WORK))
        for name in ("SETTINGS_FILE", "BATCH_FILE"):    # keep the real settings untouched
            self.addCleanup(setattr, g, name, getattr(g, name))
        g.SETTINGS_FILE, g.BATCH_FILE = folder / "settings.json", folder / "batch.json"
        self.addCleanup(setattr, vc, "ADS_LIBRARY", vc.ADS_LIBRARY)    # not the real library
        vc.ADS_LIBRARY = self.library = folder / "ads.json"
        self.errors, self.infos = [], []
        for name, sink in (("showerror", self.errors), ("showinfo", self.infos)):
            self.addCleanup(setattr, messagebox, name, getattr(messagebox, name))
            setattr(messagebox, name, lambda title, text, sink=sink, **k: sink.append(text))
        self.app = g.App(self.root)
        self.addCleanup(self.root.destroy)
        self.app.add_paths([WORK / "base.mp4", WORK / "offgrid.mp4"])
        self.a, self.b = list(self.app.items)
        self.root.update()

    def click(self, iid, state=0):
        bbox = self.app.tree.bbox(iid)
        event = type("Event", (), {"state": state, "x": 5, "y": bbox[1] + 3})()
        self.app.row_clicked(event)
        return self.app.job_dialog

    def marks_text(self, iid):
        for _ in range(200):
            self.root.update()
            text = self.app.tree.set(iid, "marks")
            if text and text != "checking…":
                return text
            time.sleep(0.05)
        self.fail("the marks were not checked")

    def test_each_row_shows_what_the_marks_check_found(self):
        self.app.add_paths([WORK / "seams.mp4", WORK / "seams_early.mp4"])
        ok, early = list(self.app.items)[2:]
        self.assertEqual(self.marks_text(ok), "marks confirmed")
        self.assertEqual(self.marks_text(early), "check 1 of 2 marks")
        self.assertIn("warn", self.app.tree.item(early, "tags"))
        self.assertNotIn("warn", self.app.tree.item(ok, "tags"))
        self.assertEqual(self.marks_text(self.a), "can't verify the marks")
        text, warn = self.app.marks_report(early)
        self.assertTrue(warn)
        self.assertIn("ad starts: the seam is +4.0 s", text)

    def test_the_job_window_lists_the_marks_that_need_a_look(self):
        self.app.add_paths([WORK / "seams_early.mp4"])
        iid = list(self.app.items)[-1]
        self.marks_text(iid)
        dlg = self.click(iid)
        found = []
        def walk(w):
            for c in w.winfo_children():
                if isinstance(c, self.tk.Label):
                    found.append(c.cget("text"))
                walk(c)
        walk(dlg.win)
        self.assertTrue(any("ad starts: the seam is +4.0 s" in t for t in found), found)

    def test_a_row_keeping_ads_is_not_checked(self):
        opts = dataclasses.replace(self.app.items[self.a]["opts"], remove_ads=False)
        self.app.set_job_options(self.a, opts)
        self.assertEqual(self.app.tree.set(self.a, "marks"), "")

    def test_disc_rows_have_no_marks_check(self):
        iid = self.app.tree.insert("", "end", values=("Disc", "DVD", "Queued"))
        self.app.items[iid] = {"src": Path("disc"), "rel": Path("."), "title": 2,
                               "opts": self.app.items[self.a]["opts"]}
        self.app.queue_marks(iid)
        self.assertEqual(self.app.marks_report(iid), ("", False))
        self.assertEqual(self.app.tree.set(iid, "marks"), "")

    # -- the review window
    def review(self, name="seams_early.mp4", breaks=((6, 16),)):
        self.done = []
        dlg = self.g.ReviewDialog(self.app, WORK / name, [list(b) for b in breaks],
                                  vc.DEFAULT_PATTERN, self.done.append, self.root)
        self.addCleanup(lambda: dlg.win.winfo_exists() and dlg.close())
        self.root.update()
        return dlg

    def test_review_nudging_typing_and_committing(self):
        dlg = self.review()
        self.assertEqual(dlg.breaks, [[6, 16]])
        self.assertEqual(dlg.edge_vars[0].get(), "0:00:06.0")
        dlg.nudge(0, 1)
        self.assertEqual(dlg.breaks, [[7.0, 16]])
        dlg.edge_vars[1].set("0:00:15.5")
        dlg.typed(1)
        self.assertEqual(dlg.breaks, [[7.0, 15.5]])
        dlg.edge_vars[0].set("17")
        dlg.typed(0)
        self.assertEqual(dlg.breaks, [[7.0, 15.5]], "a break can't start after it ends")
        self.assertIn("start before it ends", dlg.msg.cget("text"))
        dlg.edge_vars[0].set("garbage")
        dlg.typed(0)
        self.assertIn("Type a time", dlg.msg.cget("text"))
        dlg.commit()
        self.assertEqual(self.done, [[[7.0, 15.5]]])
        self.assertFalse(dlg.win.winfo_exists())

    def test_review_adding_removing_and_starting_over(self):
        dlg = self.review()
        dlg.pos = 25.0
        dlg.new_break()
        self.assertEqual(dlg.breaks, [[6, 16], [25.0, 40.0]], "30 s, but not past the end")
        dlg.set_edge(1, 31)
        dlg.remove_break()
        self.assertEqual(dlg.breaks, [[6, 16]])
        dlg.remove_break()
        dlg.remove_break()
        self.assertEqual(dlg.breaks, [])
        dlg.start_over()
        self.assertEqual(dlg.breaks, [[6, 16]], "back to the file's own ad chapter")
        dlg.close()
        self.assertEqual(self.done, [])

    def test_review_snaps_an_edge_to_the_black_silent_gap(self):
        dlg = self.review()
        dlg.snap(0)
        for _ in range(100):
            self.root.update()
            if abs(dlg.breaks[0][0] - 6) > 1:
                break
            time.sleep(0.1)
        self.assertAlmostEqual(dlg.breaks[0][0], 10.0, delta=0.6)

    def test_overlapping_breaks_are_joined_when_committed(self):
        dlg = self.review(breaks=((5, 12), (10, 20)))
        dlg.commit()
        self.assertEqual(self.done, [[[5.0, 20.0]]])

    def test_a_job_keeps_the_breaks_chosen_in_the_review(self):
        dlg = self.click(self.a)
        self.assertEqual(dlg.marks, None)
        dlg.set_marks([[20.0, 26.0]])
        self.assertIn("1 ad break chosen by you", dlg.marks_label.cget("text"))
        dlg.save()
        self.assertEqual(self.app.items[self.a]["opts"].marks, [[20.0, 26.0]])
        self.assertEqual(self.app.tree.set(self.a, "marks"), "1 break, yours")
        self.assertEqual(self.app.marks_report(self.a), ("Ad breaks chosen by you.", False))
        import dataclasses
        saved = json.loads(self.g.BATCH_FILE.read_text())["items"][0]["opts"]["marks"]
        self.assertEqual(saved, [[20.0, 26.0]])
        self.assertEqual(dataclasses.asdict(self.app.items[self.a]["opts"])["marks"],
                         [[20.0, 26.0]])

    # -- ads remembered from other files
    def test_known_ads_show_in_an_unmarked_row_and_start_the_review(self):
        ensure_melodies()
        vc.learn_ads(WORK / "ads1.mp4", [[60, 80], [140, 160]], self.library)
        self.app.add_paths([WORK / "ads2.mp4"])
        iid = list(self.app.items)[-1]
        self.assertEqual(self.wait_for(iid, lambda t: "known" in t), "2 known ads: review")
        self.assertIn("warn", self.app.tree.item(iid, "tags"))
        self.assertIn("remembered from other files", self.app.marks_report(iid)[0])
        dlg = self.click(iid)
        dlg.review()
        rv = [w for w in self.root.winfo_children()
              if isinstance(w, self.tk.Toplevel) and w.title() == "Review ad breaks"][0]
        rv.destroy()
        combined = vc.combine_breaks([], self.app.items[iid]["known"])
        self.assertEqual(len(combined), 2)

    def test_a_known_ad_outside_the_marks_is_pointed_out(self):
        ensure_melodies()
        vc.learn_ads(WORK / "ads1.mp4", [[60, 80], [140, 160]], self.library)
        self.app.add_paths([WORK / "ads2_marked.mp4"])
        iid = list(self.app.items)[-1]
        self.assertEqual(self.wait_for(iid, lambda t: "known" in t),
                         "can't verify the marks; 1 known ad not marked")

    def test_with_nothing_remembered_the_row_is_as_before(self):
        ensure_melodies()
        self.app.add_paths([WORK / "ads2.mp4"])
        iid = list(self.app.items)[-1]
        self.assertEqual(self.wait_for(iid, lambda t: t == "no ad marks"), "no ad marks")

    def test_ads_are_remembered_only_when_the_marks_are_confirmed(self):
        log = []
        opts = vc.Options()
        self.g.App.remember_ads({"src": WORK / "seams_early.mp4", "opts": opts}, log.append)
        self.assertEqual(vc.load_ads(self.library), [], "a mark the picture doubts teaches nothing")
        self.g.App.remember_ads({"src": WORK / "seams.mp4", "opts": opts}, log.append)
        self.assertEqual(len(vc.load_ads(self.library)), 1)
        self.assertIn("remembered 1 new ad stretch", log[-1])
        ensure_melodies()
        self.g.App.remember_ads({"src": WORK / "ads1.mp4", "opts": vc.Options(marks=[[60, 80]])},
                                log.append)
        self.assertEqual(len(vc.load_ads(self.library)), 2, "the person's own breaks are trusted")

    # -- looking through a whole file for ads
    def wait_for(self, iid, wanted, tries=300):
        for _ in range(tries):
            self.root.update()
            text = self.app.tree.set(iid, "marks")
            if wanted(text):
                return text
            time.sleep(0.05)
        self.fail(f"the row stayed at {self.app.tree.set(iid, 'marks')!r}")

    def add_adbreak(self):
        self.app.add_paths([WORK / "adbreak.mp4"])
        return list(self.app.items)[-1]

    def test_find_ads_fills_the_row_and_the_review_starts_from_it(self):
        iid = self.add_adbreak()
        self.wait_for(iid, lambda t: t == "no ad marks")
        dlg = self.click(iid)
        self.assertEqual(dlg.btn_find.cget("text"), "Find ads (minutes)")
        dlg.find_ads()
        self.assertEqual(self.app.items[iid]["detect"]["state"], "queued")
        self.assertEqual(dlg.btn_find.cget("text"), "Stop looking")
        self.assertEqual(self.wait_for(iid, lambda t: "found" in t), "1 break found: review")
        self.assertIn("warn", self.app.tree.item(iid, "tags"))
        self.assertIn("1 likely ad break found", self.app.marks_report(iid)[0])
        self.assertEqual(dlg.btn_find.cget("text"), "Find ads (minutes)")
        self.assertIn("1 likely ad break found", dlg.marks_label.cget("text"))
        found = self.app.items[iid]["detected"]
        self.assertAlmostEqual(found[0][0], 20.0, delta=0.6)
        saved = json.loads(self.g.BATCH_FILE.read_text())["items"][-1]
        self.assertEqual(saved["detected"], found, "kept with the saved batch")
        dlg.review()
        rv = [w for w in self.root.winfo_children()
              if isinstance(w, self.tk.Toplevel) and w.title() == "Review ad breaks"][0]
        self.assertTrue(rv.winfo_exists())
        rv.destroy()
        self.assertIsNone(self.app.items[iid]["opts"].marks, "nothing is cut until it is accepted")

    def test_the_batch_option_looks_for_ads_in_files_without_marks_only(self):
        self.app.v_detect.set(True)
        iid = self.add_adbreak()
        self.assertEqual(self.wait_for(iid, lambda t: "found" in t), "1 break found: review")
        self.assertIsNone(self.app.items[self.a].get("detect"), "a file with marks is left alone")
        self.assertIsNone(self.app.items[self.a].get("detected"))

    def test_without_the_batch_option_nothing_is_scanned_unasked(self):
        iid = self.add_adbreak()
        self.wait_for(iid, lambda t: t == "no ad marks")
        for _ in range(20):
            self.root.update()
            time.sleep(0.05)
        self.assertIsNone(self.app.items[iid].get("detect"))
        self.assertEqual(self.app.tree.set(iid, "marks"), "no ad marks")

    def test_a_search_can_be_stopped(self):
        iid = self.add_adbreak()
        self.wait_for(iid, lambda t: t == "no ad marks")
        self.app.queue_detect(iid)
        self.app.stop_detect(iid)
        self.assertEqual(self.app.tree.set(iid, "marks"), "stopping…")
        self.wait_for(iid, lambda t: t == "no ad marks")
        self.assertIsNone(self.app.items[iid].get("detected"))

    def test_removing_a_row_stops_its_search(self):
        iid = self.add_adbreak()
        self.wait_for(iid, lambda t: t == "no ad marks")
        self.app.queue_detect(iid)
        stop = self.app.items[iid]["detect"]["stop"]
        self.app.tree.selection_set(iid)
        self.app.remove_selected()
        self.assertTrue(stop.is_set())

    def test_accepting_the_found_breaks_makes_them_the_jobs_cut(self):
        iid = self.add_adbreak()
        self.wait_for(iid, lambda t: t == "no ad marks")
        self.app.queue_detect(iid)
        self.wait_for(iid, lambda t: "found" in t)
        dlg = self.click(iid)
        dlg.set_marks(self.app.items[iid]["detected"])
        dlg.save()
        self.assertEqual(self.app.tree.set(iid, "marks"), "1 break, yours")
        kind, dst, _ = run(WORK / "adbreak.mp4", self.app.items[iid]["opts"], WORK / "gui-found")
        self.assertEqual(kind, "done")
        self.assertAlmostEqual(duration(dst), 60, delta=0.8)

    def test_a_click_opens_a_waiting_row_only(self):
        self.assertIsNone(self.click(self.a, state=0x1), "Shift-click only selects")
        self.assertIsNone(self.click(self.a, state=0x4), "Ctrl-click only selects")
        self.app.tree.set(self.b, "status", "Running… 5%")
        self.assertIsNone(self.click(self.b))
        self.app.tree.set(self.b, "status", "Done → x.mp4")
        self.assertIsNone(self.click(self.b))
        self.app.tree.set(self.b, "status", "Failed: x")
        self.assertIsNotNone(self.click(self.b), "a failed job can be changed and retried")

    def test_changes_are_applied_to_that_job_only(self):
        dlg = self.click(self.a)
        p = dlg.panel
        p.v_keyframe.set(True)
        p.v_start_on.set(True)
        p.v_start.set("7")
        p.v_subs.set(True)
        dlg.v_name.set("Episode One.mp4")
        dlg.save()
        o = self.app.items[self.a]["opts"]
        self.assertEqual((o.exact, o.skip_start, o.subtitles, o.output_name),
                         (False, 7.0, True, "Episode One"))
        row = self.app.tree.set(self.a, "options")
        self.assertIn("skip start 7s", row)
        self.assertIn("name: Episode One.mp4", row)
        other = self.app.items[self.b]["opts"]
        self.assertEqual((other.exact, other.skip_start, other.output_name), (True, 0.0, ""))

    def test_the_dialog_shows_what_the_job_has(self):
        self.app.panel.v_crop_on.set(True)
        self.app.panel.v_crop["left"].set("80")
        self.app.panel.v_codec.set("H.264")
        self.app.add_paths([WORK / "margins.mp4"])
        iid = list(self.app.items)[-1]
        self.app.panel.v_crop_on.set(False)              # the main window moves on ...
        p = self.click(iid).panel                          # ... the job keeps its own
        self.assertEqual((p.v_crop_on.get(), p.v_crop["left"].get()), (True, "80"))

    def test_bad_values_are_refused_and_change_nothing(self):
        dlg = self.click(self.a)
        dlg.panel.v_start_on.set(True)
        dlg.panel.v_start.set("abc")
        dlg.save()
        self.assertTrue(self.errors)
        self.assertEqual(self.app.items[self.a]["opts"].skip_start, 0.0)
        self.assertTrue(dlg.win.winfo_exists(), "the dialog stays open")
        dlg.panel.v_start_on.set(False)
        dlg.v_name.set("a/b")
        dlg.save()
        self.assertIn("can't contain", dlg.msg.cget("text"))
        self.assertEqual(self.app.items[self.a]["opts"].output_name, "")

    def test_use_the_main_windows_options_keeps_the_name(self):
        dlg = self.click(self.a)
        dlg.v_name.set("Mine")
        dlg.save()
        self.app.panel.v_preset.set("veryfast")
        self.app.panel.v_scale_on.set(True)
        self.app.panel.v_maxh.set("360")
        dlg = self.click(self.a)
        dlg.use_main()
        self.assertEqual((dlg.panel.v_preset.get(), dlg.panel.v_maxh.get(), dlg.v_name.get()),
                         ("veryfast", "360", "Mine"))
        self.assertEqual(self.app.items[self.a]["opts"].preset, None, "nothing saved yet")

    def test_a_job_that_has_started_can_no_longer_be_saved(self):
        dlg = self.click(self.a)
        dlg.v_name.set("Too late")
        self.app.tree.set(self.a, "status", "Running… 1%")
        dlg.save()
        self.assertTrue(self.infos)
        self.assertEqual(self.app.items[self.a]["opts"].output_name, "")

    def test_a_dvd_job_has_its_own_options(self):
        iid = self.app.tree.insert("", "end", values=("Disc - title 3", "DVD", "Queued"))
        self.app.items[iid] = {"src": Path("disc.iso"), "rel": Path("."), "title": 3,
                               "opts": vc.Options(dvd_audio=2, deinterlace="off")}
        dlg = self.click(iid)
        p = dlg.panel
        self.assertTrue(p.dvd)
        self.assertIsNone(p.cb_keyframe, "no ad or skip rows for a disc")
        self.assertEqual((p.v_audio.get(), p.v_deint.get()), ("Track 2", "Off"))
        p.v_audio.set("All tracks")
        p.v_deint.set("Always")
        p.v_scale_on.set(True)
        p.v_maxh.set("240")
        dlg.v_name.set("Chosen")
        dlg.save()
        o = self.app.items[iid]["opts"]
        self.assertEqual((o.dvd_audio, o.deinterlace, o.max_height, o.output_name),
                         (0, "always", 240, "Chosen"))
        self.assertIn("max height 240", self.app.tree.set(iid, "options"))

    def test_graphics_card_choice_is_kept_per_job_and_described(self):
        self.app.hardware_found(True)
        dlg = self.click(self.a)
        dlg.panel.v_hw.set(True)
        dlg.panel.v_reencode.set(True)
        dlg.save()
        self.assertEqual(self.app.items[self.a]["opts"].hardware, "auto")
        self.assertIn("graphics card", self.app.tree.set(self.a, "options"))
        self.assertEqual(self.app.items[self.b]["opts"].hardware, "off")
        self.assertTrue(self.click(self.a).panel.v_hw.get(), "the dialog shows it again")

    def test_no_graphics_card_disables_the_box(self):
        self.app.hardware_found(False)
        dlg = self.click(self.a)
        self.assertEqual(str(dlg.panel.cb_hw.cget("state")), "disabled")
        self.assertFalse(dlg.panel.v_hw.get())

    def test_unticked_settings_stay_unticked_after_a_restart(self):
        self.app.v_chime.set(False)
        self.app.panel.v_hw.set(False)
        self.app.save_settings()
        saved = self.g.load_settings()
        self.assertIs(saved["chime"], False)
        self.assertIs(saved["hardware"], False)

    def test_time_left_appears_only_when_there_is_something_to_say(self):
        app = self.app
        app.counts, app.batch_size = {"done": 1, "skipped": 0, "failed": 0}, 4
        app.weights = {self.a: 100, self.b: 100}
        app.total_w, app.done_w, app.cur_frac = 400, 100, None
        app.t0 = time.monotonic() - 5
        self.assertEqual(app.working_text(), "Working… 1 of 4", "too early to guess")
        app.t0 = time.monotonic() - 600                    # a quarter done in 10 minutes
        self.assertIn("about 30 min left", app.working_text())
        app.cur_frac = (self.a, 0.5)                       # half of the next file as well
        self.assertIn("about 17 min left", app.working_text())

    def test_time_left_wording(self):
        t = self.g.App.time_left
        self.assertEqual((t(20), t(95), t(3600), t(5460)),
                         ("less than a minute", "about 2 min", "about 1 h 00 min", "about 1 h 31 min"))

    def test_dvd_titles_remember_their_length_in_the_saved_batch(self):
        iid = self.app.tree.insert("", "end", values=("Disc", "DVD", "Queued"))
        self.app.items[iid] = {"src": Path("disc.iso"), "rel": Path("."), "title": 2,
                               "duration": 1500.0, "opts": vc.Options()}
        self.app.save_batch()
        saved = json.loads(self.g.BATCH_FILE.read_text())["items"][-1]
        self.assertEqual(saved["duration"], 1500.0)
        self.assertEqual(self.g.App.weight(self.app.items[iid]), 1500.0 * 400_000)

    def test_stop_now_discards_the_file_and_keeps_the_rest_waiting(self):
        from tkinter import messagebox
        real = messagebox.askyesno
        self.addCleanup(setattr, messagebox, "askyesno", real)
        messagebox.askyesno = lambda *a, **k: True
        for iid in (self.a, self.b):
            o = self.app.items[iid]["opts"]
            self.app.items[iid]["opts"] = dataclasses.replace(
                o, reencode=True, preset="veryslow", quality=10)
        out = WORK / "gui-stop"
        self.app.v_output.set(str(out))
        self.app.start()
        deadline = time.time() + 5
        while time.time() < deadline and "%" not in self.app.tree.set(self.a, "status"):
            self.root.update()
            time.sleep(0.05)
        self.app.cancel_now()
        deadline = time.time() + 30
        while self.app.running and time.time() < deadline:
            self.root.update()
            time.sleep(0.05)
        self.assertFalse(self.app.running)
        self.assertEqual([self.app.tree.set(i, "status") for i in (self.a, self.b)],
                         ["Cancelled", "Cancelled"])
        self.assertEqual(list(out.glob("*.mp4")), [], "nothing half-written is left")
        self.assertTrue(all(self.app.is_pending(i) for i in (self.a, self.b)),
                        "they can be started again")
        self.assertEqual(str(self.app.btn_cancel.cget("state")), "disabled")

    def drop_data(self, *paths):
        """What the drop extension hands over: a Tcl list of paths."""
        return self.tk._join(tuple(str(p) for p in paths))

    def test_dropped_videos_and_folders_join_the_batch(self):
        folder = Path(tempfile.mkdtemp(dir=WORK))
        spaced = folder / "Show {1} - s01e01 café.mp4"       # spaces, braces, accents
        shutil.copy(WORK / "base.mp4", spaced)
        sub = folder / "season 2"
        sub.mkdir()
        shutil.copy(WORK / "base.mp4", sub / "ep.mkv")
        notes = folder / "notes.txt"
        notes.write_text("not a video")
        self.app.files_dropped(self.drop_data(spaced, sub, notes))
        names = [self.app.tree.set(i, "file") for i in self.app.items]
        self.assertIn(spaced.name, names)
        self.assertIn("ep.mkv", names)
        self.assertNotIn("notes.txt", names)
        self.assertIn("note: notes.txt is not a video file, ignored",
                      self.app.log.get("1.0", "end"))

    def test_a_dropped_disc_is_read_as_a_dvd(self):
        folder = Path(tempfile.mkdtemp(dir=WORK))
        iso, other = folder / "disc.iso", folder / "second.iso"
        iso.write_bytes(b"x")
        other.write_bytes(b"x")
        scanned = []
        self.app.scan_dvd = scanned.append
        before = len(self.app.items)
        self.app.files_dropped(self.drop_data(iso, other))
        self.assertEqual(scanned, [str(iso)])
        self.assertEqual(len(self.app.items), before, "a disc is not added as a file")
        self.assertIn("only one disc", self.app.log.get("1.0", "end"))

    def test_nothing_is_added_while_a_batch_runs(self):
        self.app.running = True
        before = len(self.app.items)
        self.app.files_dropped(self.drop_data(WORK / "margins.mp4"))
        self.app.running = False
        self.assertEqual(len(self.app.items), before)
        self.assertIn("when the batch has finished", self.app.log.get("1.0", "end"))

    def test_the_extension_hands_drops_to_the_window(self):
        if not self.app.dnd:
            self.skipTest("the drag-and-drop extension (tkdnd) is not installed")
        # tkdnd runs the widget's binding with %D replaced by the dropped data
        for widget in (self.root, self.app.tree, self.app.empty_label):
            script = self.root.tk.call("bind", str(widget), "<<Drop:DND_Files>>")
            self.assertTrue(script, f"{widget} accepts drops")
        script = self.root.tk.call("bind", str(self.app.tree), "<<Drop:DND_Files>>")
        data = self.tk._join((self.drop_data(WORK / "margins.mp4"),))
        self.assertEqual(self.root.tk.eval(script.replace("%D", data)), "copy")
        deadline = time.time() + 5
        while time.time() < deadline and not any(
                self.app.tree.set(i, "file") == "margins.mp4" for i in self.app.items):
            self.root.update()
            time.sleep(0.02)
        self.assertTrue(any(self.app.tree.set(i, "file") == "margins.mp4"
                            for i in self.app.items))

    def test_output_format_is_chosen_per_job_and_shown_in_the_name_row(self):
        dlg = self.click(self.a)
        self.assertEqual(dlg.ext_label.cget("text"), ".mp4")
        dlg.panel.v_format.set("MKV")
        self.assertEqual(dlg.ext_label.cget("text"), ".mkv")
        self.assertIn("(no ads).mkv", dlg.hint.cget("text"))
        dlg.v_name.set("Film")
        dlg.save()
        self.assertEqual(self.app.items[self.a]["opts"].format, "mkv")
        row = self.app.tree.set(self.a, "options")
        self.assertIn("MKV", row)
        self.assertIn("name: Film.mkv", row)
        self.assertEqual(self.app.items[self.b]["opts"].format, "mp4", "other jobs are unchanged")
        saved = json.loads(self.g.BATCH_FILE.read_text())["items"][0]
        self.assertEqual(saved["opts"]["format"], "mkv")

    def test_same_as_source_follows_each_file(self):
        self.app.add_paths([WORK / "aac.mkv"])
        mkv = list(self.app.items)[-1]
        for iid, expected in ((self.a, ".mp4"), (mkv, ".mkv")):
            dlg = self.click(iid)
            dlg.panel.v_format.set("Same as source")
            self.assertEqual(dlg.ext_label.cget("text"), expected)
            dlg.win.destroy()

    def test_a_dvd_job_can_take_subtitles_into_an_mkv(self):
        iid = self.app.tree.insert("", "end", values=("Disc - title 2", "DVD", "Queued"))
        self.app.items[iid] = {"src": Path("disc.iso"), "rel": Path("."), "title": 2,
                               "opts": vc.Options()}
        dlg = self.click(iid)
        self.assertEqual(dlg.ext_label.cget("text"), ".mp4")
        dlg.panel.v_subs.set(True)
        dlg.panel.v_format.set("MKV")
        self.assertEqual(dlg.ext_label.cget("text"), ".mkv")
        dlg.save()
        opts = self.app.items[iid]["opts"]
        self.assertEqual((opts.format, opts.subtitles), ("mkv", True))
        self.assertIn("subtitles", self.app.tree.set(iid, "options"))

    def test_the_format_is_remembered(self):
        self.app.panel.v_format.set("MKV")
        self.app.save_settings()
        self.assertEqual(self.g.load_settings()["format"], "mkv")

    def test_changes_survive_a_restart(self):
        dlg = self.click(self.a)
        dlg.v_name.set("Kept")
        dlg.panel.v_subs.set(True)
        dlg.save()
        saved = json.loads(self.g.BATCH_FILE.read_text())["items"][0]
        self.assertEqual((saved["opts"]["output_name"], saved["opts"]["subtitles"]),
                         ("Kept", True))

    def test_the_edited_job_is_what_runs(self):
        dlg = self.click(self.a)
        dlg.v_name.set("Edited job")
        dlg.panel.v_keyframe.set(True)
        dlg.save()
        self.app.v_output.set(str(WORK / "gui-run"))
        self.app.tree.delete(self.b)
        self.app.items.pop(self.b)
        self.app.start()
        deadline = time.time() + 120
        while self.app.running and time.time() < deadline:
            self.root.update()
            time.sleep(0.05)
        self.assertEqual(self.app.tree.set(self.a, "status"), "Done → Edited job.mp4")
        self.assertTrue((WORK / "gui-run" / "Edited job.mp4").exists())


class CommandLine(unittest.TestCase):
    def cli(self, *args):
        return subprocess.run([sys.executable, "-I", str(ROOT / "video_cleanup.py"), *args],
                              capture_output=True, text=True, cwd=WORK)

    def test_version(self):
        r = self.cli("--version")
        self.assertEqual(r.stdout.strip(), f"video-cleanup {vc.__version__}")

    def test_dry_run_and_output_folder(self):
        r = self.cli("-n", "-o", "cli-out", "base.mp4")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("removing 6.0s", r.stdout)
        self.assertFalse((WORK / "cli-out").exists())

    def test_conversion_with_a_relative_path(self):
        r = self.cli("-o", "cli-real", "--auto-crop", "--preset", "ultrafast", "margins.mp4")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(size(WORK / "cli-real" / "margins (cropped).mp4"), (480, 360))

    def test_output_name(self):
        r = self.cli("-o", "cli-name", "--output-name", "Chosen name.mp4", "base.mp4")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((WORK / "cli-name" / "Chosen name.mp4").exists())

    def test_output_name_needs_one_file(self):
        r = self.cli("-n", "--output-name", "x", "base.mp4", "offgrid.mp4")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("exactly one", r.stderr)
        r = self.cli("-n", "--output-name", "a/b", "base.mp4")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("output-name", r.stderr)

    def test_bad_input_fails(self):
        self.assertNotEqual(self.cli("missing.mp4").returncode, 0)
        self.assertNotEqual(self.cli("--crop-left", "-5", "base.mp4").returncode, 0)

    def test_bad_pattern_fails(self):
        r = self.cli("--pattern", "(", "base.mp4")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("pattern", r.stderr)


class Release(unittest.TestCase):
    def test_version_is_the_same_everywhere(self):
        v = vc.__version__
        self.assertRegex(v, r"^\d+\.\d+\.\d+$")
        iss = (ROOT / "video_cleanup.iss").read_text()
        self.assertIn(f'MyAppVersion "{v}"', iss)
        self.assertIn(f"video-cleanup_{v}_all.deb", (ROOT / "README.md").read_text())

    def test_gui_describes_dvd_items(self):
        try:
            import video_cleanup_gui as g
        except ImportError as e:                       # no tkinter
            self.skipTest(str(e))
        text = g.App.describe_dvd(vc.Options(codec="h265", max_height=480, dvd_audio=2,
                                             deinterlace="always"))
        for part in ("DVD", "H.265", "max height 480", "audio 2", "always"):
            self.assertIn(part, text)


if __name__ == "__main__":
    unittest.main()
