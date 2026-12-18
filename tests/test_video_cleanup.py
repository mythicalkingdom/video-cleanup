"""Automated tests for Video Cleanup. Run from the project folder with

    python3 -m unittest discover -s tests -v

The tests make their own small test videos with ffmpeg (about 20 seconds of set-up), so
they need ffmpeg and ffprobe with libx264. Tests that need an optional encoder (H.265, VP9,
FLAC) or one of the files in private_samples/ skip themselves when it is missing.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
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

    def test_left_out_by_default(self):
        _, out, _ = run(WORK / "subs.mp4", vc.Options(), WORK / "nosub")
        self.assertNotIn("subtitle", [c[0] for c in codecs(out)])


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
