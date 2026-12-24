# Video Cleanup

Two small Python programs that remove advertisements from downloaded video files
**without re-encoding the whole video** (unless you crop it), so it is fast (a few seconds per file) and
there is no quality loss except for a fraction of a second next to each cut.

| File | What it is |
|---|---|
| `video_cleanup.py` | Command-line tool (also the engine used by the GUI) |
| `video_cleanup_gui.py` | Tk window for building a batch of files/folders and running it in the background |

## Requirements

- Python 3.10 or newer (tested on 3.13). The GUI needs Tk (`python3-tk` on Debian/Ubuntu;
  it is included with Python on Windows). Not needed if you use the Windows installer.
- **FFmpeg**, which includes `ffprobe`, built with the `libx264` encoder (most builds are).
  It must be on your `PATH`, or `ffmpeg` and `ffprobe` can sit in the same folder as the
  program (or in an `ffmpeg` / `ffmpeg\bin` subfolder of it).
  - Windows: `winget install Gyan.FFmpeg` (then restart the program)
  - Debian/Ubuntu: `sudo apt install ffmpeg`
  - macOS: `brew install ffmpeg`

If FFmpeg is missing, both programs tell you so and how to install it.

## Windows

Also supported on Windows 10/11. Download `VideoCleanup_setup.exe` (installer) or
the standalone `VideoCleanup.exe` from the
[Releases](https://github.com/mythicalkingdom/video-cleanup/releases) page. You still need
FFmpeg (see above); the app tells you if it can't find it. Or run from source with
`python video_cleanup_gui.py` / `python video_cleanup.py`.

To build the executable and installer yourself (like mk_ssh):

```
pip install -r requirements.txt
python build.py                 # -> dist\VideoCleanup.exe
iscc video_cleanup.iss          # -> dist\installer\VideoCleanup_setup.exe (needs Inno Setup 6)
```

On Linux you can build both under wine instead: `tools/build-win.sh` (exe only) or
`tools/build-win.sh installer`. PyInstaller can't cross-compile, so the first run sets up a
private wine prefix (`~/.local/share/video_cleanup-wine`) with Windows Python and
PyInstaller; the installer step runs Inno Setup from your normal `~/.wine`. See the header
of the script for the settings. The built installer installs, starts and uninstalls cleanly
under wine.

Pushing a tag such as `v1.0.0` builds both on GitHub Actions and attaches them to a
release; the workflow can also be started by hand from the Actions tab.

## Linux package (.deb)

Debian, Ubuntu and derivatives can install the `.deb` from the releases page:

```
sudo apt install ./video-cleanup_1.7.0_all.deb
```

It pulls in Python 3, Tk and ffmpeg (and recommends `tkdnd`, for drag and drop), adds a "Video Cleanup" menu entry, and installs two
commands: `video-cleanup` (the window) and `video-cleanup-cli` (the command line).
Both have man pages (`man video-cleanup-cli`); the sources are in `man/`.
To build it yourself: `tools/build-deb.sh` (needs `dpkg-deb`; the result is in `dist/`).

## How it works

The files this was written for mark each ad break as an MP4 **chapter titled
"Advertisement"**. The script reads the chapters and keeps everything else:

1. Video and audio are cut separately, so each is cut exactly where it should be.
2. Almost everything is **stream-copied** (no re-encoding).
3. A cut rarely falls on a keyframe, so the short stretch (normally well under a second)
   between each cut and the nearest keyframe is **re-encoded** (H.264, CRF 14, same
   profile/level/pixel format as the source). This makes the cuts frame-exact.
4. The pieces keep their original timestamps, shifted back by the length of the ads
   removed before them, so audio and video stay in sync.

The output is a new `.mp4`, or a `.mkv` if you choose that (see *Output format* below). Your
original is never modified.

Files are only changed if they contain an advertisement chapter (or you ask for
`--skip-start` / `--skip-end`). Otherwise they are skipped with a message.

### Checking the marks

A mark can be in the wrong place: if one is a few seconds early, the cut removes the end of the
film. `--check-marks` (and the **Ad marks** column in the window) looks at the picture and sound
within 30 seconds of each place where an ad starts or ends. Between a film and its ads a
broadcast recording usually has a stretch where the picture is black and the sound silent. A
mark at one of those is **confirmed**; a mark that has one a few seconds away is **flagged**,
and the message says how far away and where. It takes a few seconds per file and cuts nothing.

- *marks confirmed*, *3 of 5 marks confirmed*: every mark that could be judged has a seam.
- *check 2 of 7 marks*: those marks sit away from a seam. Click the row to see which.
- *can't verify the marks*: there is no black, silent gap anywhere near the marks, which is
  common when ads are joined to a streamed film without one. The picture says nothing, so
  there is no warning; trust the marks as before.

This is a warning only. Nothing is changed or skipped because of it.

### Finding ads in a file without marks

`--detect` (and **Find ads** in a job's options window) looks through the whole file for
likely ad breaks. It reads every frame once, so a film takes several minutes (about 3 minutes
for a 90-minute 720p recording), and it is **never started unless you ask**: press the button,
or tick **Look for ads in files without marks** under the list to do it for each file the mark
check found no ad marks in.

It works on what a broadcast recording leaves between a film and its ads: the picture goes black
and the sound silent for a moment, and the ads cut from shot to shot every second or two while a
film holds each shot for ten or so. The file is split at those black, silent gaps, the stretches
that cut much faster than the rest of the file are taken as ads, and neighbouring ones are
joined. Ads shorter than 15 s or longer than 7 minutes are dropped.

This is a **guess**. On the recording it was developed on it found four of five breaks with the
edges within a second (it missed a two-second tail), and it found none in four ad-free
episodes of another show; that is a small test. It will miss ads that are joined to a film
without a black, silent gap (common in streamed files), and may take a fast-cut stretch of the
film for an ad. So it only proposes: the row says "3 breaks found: review", nothing is cut,
and **Review ad breaks** opens with the found breaks so you can check the frames at each
edge, move them, remove false ones and add missed ones. The command line prints the breaks
as options for you to check and use: `--cut 1010-1146.5 --cut 2371-2477.6`.

`--cut START-END` (times as seconds or `h:mm:ss`; repeat it) removes exactly those stretches
from one file, instead of its ad chapters.

### Ads seen before

The same ad plays again and again, in other recordings too. Video Cleanup can remember the
*sound* of the ads it cuts, and recognise them in other files in a few seconds (it reads only
the sound):

- **Remembering.** After a file is cut, the ads that were cut are remembered if they are
  certain: the breaks you chose in **Review ad breaks** or gave with `--cut`, or the file's own
  ad marks when the picture confirms every one of them (see *Checking the marks*). Marks that
  look wrong are never remembered, because a wrong mark would teach the library to recognise
  the film itself as an ad. In the window this is the checkbox **Remember the ads that were cut**
  (on by default); on the command line it is `--remember-ads`.
- **Recognising.** When a file is added, the window listens for remembered ads in it. The Ad marks
  column then says "2 known ads: review" for a file without marks, or "...; 1 known ad not
  marked" for a file whose marks miss one, and **Review ad breaks** opens with those stretches
  included. `--recognise` prints them. `--detect` includes them too. The edges of a recognised
  stretch are good to about a second (the review window shows the frames).
- **What is stored.** A list of numbers derived from the sound (one per eighth of a second), the
  length, a date and a count, in `.video_cleanup_ads.json` in your home folder (or the file given
  with `--ads-library`). No picture, name or path is kept. Delete the file to forget everything.

In a test, two captures of one film from different sources (different resolution, bitrate and
ads) shared several ads: the ads cut from one were found inside the other's ad breaks, and nowhere
in its ninety minutes of film.

### Reviewing and editing the ad breaks

In the window, click a waiting row and press **Review ad breaks…** to see and change where the
ads are cut. It works on files with marks (to correct a mark that the check flagged) and on files
without any (to cut ads by hand):

- The **timeline** shows each break in red. Click or drag on it to look at another place; the
  frame at that place is shown, with buttons to step by 0.1, 1 or 10 seconds.
- **New break from here** starts a 30 s break at the current place; **Starts here** and
  **Ends here** set an edge of the selected break to the current place. **Remove break** deletes
  one; **Start over** goes back to the file's own ad chapters.
- For the selected break, the start and end can be typed (`1:02:03.5`, `62:03` or `3723.5`), or
  moved by 0.1 or 1 second. Under each edge are the frames 0.1 s **before** and **after** it,
  labelled *kept* or *removed*, so you can see that the film ends and the ad begins exactly there.
  **Snap to gap** moves the edge to the middle of the nearest black, silent gap within 30 s.
- When breaks were found by **Find ads** the window opens with them; they are a guess, so
  check the frames at each edge.
- **Use these breaks** hands the list to the job. Overlapping breaks are joined. The file's own
  ad chapters are then **not used** for that job: a break you didn't list stays in, and an
  empty list removes nothing. Save the job's options to keep it; the choice is remembered with
  the saved batch.

### Output names

`<name> (no ads).mp4`, or `<name> (trimmed).mp4` when no ad was removed (only a
start/end skip), or `<name> (cropped).mp4` when only a crop was done. An existing file is **never overwritten**: a number is added instead,
for example `<name> (no ads) (1).mp4`.

You can choose the name yourself for a single file: `--output-name NAME` on the command line, or
the job options window in the app (click the row). DVD titles are named `<disc> - title NN.mp4`.

### What is not carried over

The **chapters** (minus the advertisement ones, re-timed to the new video) and the file's
**tags** (title, artist, comment, and so on) are kept, as is each audio track's language.
Cover art and per-stream tags other than the language are not. Subtitles are dropped
unless you ask for them (see `--subtitles`).

## Command line

```
./video_cleanup.py INPUT [INPUT ...] [options]
```

Run with no arguments to print the full help.

`INPUT` is a video file, or a folder. A folder means the video files directly inside it
(`.mp4`, `.m4v`, `.mov`, `.mkv`); add `-r` to include subfolders. Files this program
produced earlier (names ending in `(no ads)`, `(trimmed)`, or those plus a number) are
skipped.

| Option | Meaning |
|---|---|
| `-o`, `--output-dir DIR` | Write results to `DIR` (created if needed). Default: beside each input. With `-r`, the subfolder layout is mirrored under `DIR`. |
| `-r`, `--recursive` | Also process video files in subfolders of any folder given. |
| `--detect` | Don't cut anything: look through each whole file for likely ad breaks and print them as `--cut` options (several minutes per film; see *Finding ads in a file without marks*). |
| `--cut START-END` | Remove this stretch (seconds or `h:mm:ss`); repeat for more. Replaces the file's ad chapters, so use it for one file. |
| `--recognise` | Don't cut anything: list the stretches of each file that are ads remembered from earlier files (seconds per file; see *Ads seen before*). |
| `--remember-ads` | After cutting a file, remember the sound of the ads that were cut so they can be recognised in other files (only certain ones: your `--cut` spans, or marks the picture confirms). |
| `--ads-library FILE` | Where the remembered ads are kept (default `.video_cleanup_ads.json` in the home folder). |
| `--check-marks` | Don't cut anything: report whether the picture and sound confirm each ad mark (see *Checking the marks*). |
| `--format mp4\|mkv\|auto` | Output file type (default `mp4`). `mkv` keeps DVD and Blu-ray **picture subtitles** and copies DTS audio; `auto` gives an `.mkv` for an `.mkv` input and an `.mp4` for anything else. See *Output format* below. |
| `--subtitles` | Carry subtitles into the output, re-timed to match the cuts (picture subtitles need `--format mkv`). Each track keeps its language, name and its default, forced and hearing-impaired flags. |
| `--skip-start SEC` | Drop the first ~`SEC` seconds (e.g. a banner), cutting at the **nearest keyframe**. |
| `--skip-end SEC` | Drop the last ~`SEC` seconds, cutting at the nearest keyframe. |
| `--crop-left PX`, `--crop-right PX`, `--crop-top PX`, `--crop-bottom PX` | Crop that many pixels from each edge. This **re-encodes the whole video** (libx264, CRF 18), so it takes minutes instead of seconds; the audio is still copied. Cuts are exact. See below. |
| `--reencode` | Re-encode the **whole video** (libx264) instead of copying it. Slow, but the cuts are exact and the quality is uniform. Implied by any crop. |
| `--quality CRF` | x264 quality for everything that is re-encoded, 0-51: lower is better and bigger (18 near-lossless, 23 is x264's own default). Default: 18 for a whole video, 14 for the short stretches next to cuts. |
| `--output-name NAME` | Name for the output file (`.mp4` or `.mkv` is added). Only when exactly one file comes out; an existing file is never overwritten (a number is added). Default: automatic, such as `<name> (no ads).mp4`. |
| `--keep-ads` | Do not remove the advertisement chapters. Use it with the other options, for example `--keep-ads --crop-left 80` crops a video and leaves its ads in. |
| `--auto-crop` | Find the borders that never change (black bars, or static margins such as the page around a screen capture) and crop them. Re-encodes the whole video. With `--dry-run` it only reports what it found. |
| `--max-height PX` | Scale the picture down to at most PX high (never up), keeping its shape. Re-encodes the whole video. |
| `--codec h264\|h265` | Codec for a whole-video re-encode (default `h264`). `h265` gives smaller files but fewer players can play it, and it implies a whole-video re-encode. |
| `--hardware off\|auto\|nvenc` | Re-encode a whole video on the graphics card (default `off`). `auto` uses it when it works, `nvenc` says so in the log when it can't. See the notes below. |
| `--preset NAME` | Encoder speed, `ultrafast` to `veryslow`. Slower gives a smaller file at the same quality. Default `medium` for a whole video, `slow` next to cuts. |
| `--list-titles` | DVD: list the titles on the disc (length, chapters, picture, audio) and stop. |
| `--title N` | DVD: the title to convert: a number, a list such as `1,3,5`, `all` (every title of two minutes or more) or `auto` (the longest; default). |
| `--audio-track N` | DVD: keep only audio track N (default: all tracks). |
| `--deinterlace auto\|always\|off` | DVD: `auto` deinterlaces only the pictures the disc marks as interlaced (default). |
| `--keyframe-cuts` | Never re-encode. Ad cuts then land on keyframes, so up to about a second of ad may remain at a cut. Fastest. |
| `-p`, `--pattern REGEX` | Case-insensitive regex for ad chapter titles. Default matches `ad`, `ads`, `advert`, `advertisement`, `advertising` (the whole title). |
| `-n`, `--dry-run` | Show what would be kept; write nothing. |

Examples:

```
./video_cleanup.py episode.mp4                         # result next to the original
./video_cleanup.py ~/Downloads/shows -r -o ~/Videos/clean
./video_cleanup.py episode.mp4 --skip-start 4 --skip-end 6 --subtitles
./video_cleanup.py -n episode.mp4                      # preview only
./video_cleanup.py episode.mp4 --keyframe-cuts         # no re-encoding at all
./video_cleanup.py episode.mp4 -p 'ad|sponsor'         # other chapter titles
```

Exit status is 0 if every file succeeded, 1 otherwise. A failed file prints a readable
error and leaves no partial output behind; the rest of the batch still runs.

### Notes on quality and re-encoding

- `--quality` sets the CRF for **all** re-encoding, including the short stretches next to
  cuts. Each step of about 6 roughly halves or doubles the file size. For already
  compressed downloads, going below 18 mostly adds size, not detail; 20-22 is smaller and
  usually fine.
- `--reencode` re-encodes the whole video without cropping, for example to give it uniform
  quality or to make exact cuts with no copied part. A file with only that is written as
  `<name> (reencoded).mp4`. Audio is still copied.
- The video must be H.264 for the normal cutting; a whole-video re-encode accepts any
  codec ffmpeg can decode, and writes H.264.

### Notes on H.265, presets and scaling

- `--codec h265` writes HEVC (tagged `hvc1`, which Apple players and TVs expect). The file
  is typically 30-50% smaller at a similar look, but it takes longer to encode, and some
  older players and TVs can't play it. Windows needs the HEVC video extension. H.264 stays
  the default.
- The default quality is CRF 18 for H.264 and 22 for H.265 (x265's numbers run higher for
  the same look). `--quality` overrides it.
- `--preset` trades time for size: `fast` is quicker, `slow` or `slower` gives smaller files.
- `--hardware auto` encodes whole videos on an NVIDIA graphics card (NVENC), H.264 or H.265.
  It is several times faster than the CPU encoder (about 2.5 times on a 3060 for 720p H.264 in
  a measured run, where the CPU encoder was already using every core; more for H.265, which is
  much slower on the CPU). `--quality` and `--preset` still apply: the quality is translated
  to the card's own scale (the CRF plus 4 for H.264, plus 8 for H.265) so that size and
  sharpness match the CPU encoder's closely, and the preset maps to its p1-p7 speeds. The
  file is not identical, and the card's encoder is a little less efficient at very low
  bitrates. It is used only where a whole video is re-encoded (also DVD titles); the short
  stretches next to a cut always use the CPU encoder so they match the copied parts. Only
  8-bit 4:2:0 pictures are supported. If the card can't be used, the CPU encoder takes over
  and the log says so. Intel and AMD encoders are not supported yet.
- `--max-height 720` shrinks a 1080p video to 720p (width follows, kept even). A picture
  that is already that small or smaller is left alone, and then nothing is re-encoded.
- Crop and scaling combine: the crop is applied first, then the scaling.

### Notes on cropping

- `--auto-crop` looks for the parts of the picture that **never change**, not just black
  ones, so it also finds static margins such as the web page around a screen capture. At
  twenty points spread over the parts that are kept it takes three frames half a second
  apart, and compares every frame with the next. Frames from different points are minutes
  apart and show different scenes, so real picture differs between them while a margin stays
  identical, even when the picture itself is still for a while. It crops only what stayed
  unchanged in **all** of the comparisons. It takes about 4-7 seconds per file.
- What it can get wrong: something at the edge that is really part of the picture but
  never changes (a permanent graphic along one side) is cropped too, and a margin with
  a clock or an animation in it is not found. Check the result with `--dry-run` or the
  GUI's **Preview…**, which shows the crop on a frame. A result that would remove more than
  a third of the width or of the height is ignored (the log says what was found, and you can
  still give the sizes yourself).

- Give the number of pixels to remove from each edge, for example
  `--crop-left 80 --crop-right 80` turns a 640x360 video into 480x360.
- Odd values are adjusted: left/top are rounded down to even numbers, and one more pixel is
  taken from the right/bottom if needed, because H.264 (4:2:0) needs an even width and height.
  The program says so when it does this.
- Use `--dry-run` to see the resulting size first. In the GUI, **Preview…** shows a frame
  with the crop outlined; type values or press **Detect borders**. To measure by hand, save a
  frame (`ffmpeg -ss 60 -i video.mp4 -frames:v 1 frame.png`) and look at it in an image
  viewer.
- With a crop the whole video is re-encoded in one pass, so `--keyframe-cuts` has no
  effect. A file with only a crop (no ads, no skips) is written as `<name> (cropped).mp4`.
- Progress is shown as a percentage in the GUI while a cropped video is encoded.

### Notes on DVDs

Give an `.iso` image, a folder that holds `VIDEO_TS`, or a drive (such as `/dev/sr0`) in place
of a video file. The window's **Add DVD…** menu lists the drives it finds. Results from a
drive go to your home folder unless you choose an output folder, and are named after the
disc's volume label. A
DVD is always re-encoded (there are no ads to cut), to an MP4 unless you choose MKV, named
`<disc> - title NN.mp4` (`.mkv`):

    video-cleanup-cli --list-titles film.iso
    video-cleanup-cli --title 2 --max-height 576 film.iso

- The title's chapters are kept; its audio is copied (AC-3 and the like) or converted to AAC
  when the output can't hold it (MKV can also hold DTS). DVD subtitles are pictures: with
  `--subtitles --format mkv` every subtitle track of the title is copied into the MKV with
  its language (an MP4 can't hold them, and the log says so).
- Crop, `--auto-crop`, `--max-height`, `--codec`, `--preset` and `--quality` work as for
  other files.
- Discs made of still pictures with narration or music (a slide for half a minute at a time)
  are recognised and encoded at a constant frame rate, tuned for stills. A plain ffmpeg
  conversion of such a disc squeezes the slides together because it discards timestamp jumps
  over 10 seconds; this program turns that off for DVDs.
- It needs ffmpeg 7.1 or newer built with libdvdnav and libdvdread (check with
  `ffmpeg -demuxers | grep dvdvideo`). Copy-protected commercial discs also need libdvdcss,
  which is not included, and this program does not try to get around the protection. A
  physical drive was tried on Linux only.
- A truncated or damaged image lists only the titles that can be read.
- Many discs have half-second filler titles (ffmpeg calls them "padding cells"); they are listed
  like any other, with a length of 0:00:00. Lengths come from the disc's own table, which can
  be longer than what is really on it, so a title may convert to less than the length shown.

### Notes on the skip options

- `--skip-start` / `--skip-end` work on files that have no ad chapters too.
- The end is measured from where the content ends (the last chapter's end, or the
  file's duration if there are no chapters).
- If no keyframe is found near the target, the skip is ignored with a message.

### Notes on different kinds of files

- **MKV (Matroska) files** work like MP4 files: chapters, tags and (with `--subtitles`)
  subtitles are read. The result is an `.mp4` unless you choose MKV output (`--format mkv`,
  or `auto`), which also keeps DTS audio and picture subtitles (see below). What an MP4
  can't hold is handled for you, with a note in the log:
  - video other than H.264 or H.265 (VP9, AV1, older MPEG-4 and so on) can't be cut by
    copying, so the whole video is re-encoded to H.264;
  - H.265 video is cut on keyframes (the short exact re-encode next to a cut needs
    H.264), so a little of an ad may remain, as with `--keyframe-cuts`;
  - audio is copied when it is AAC, AC-3, E-AC-3, MP3, MP2 or Opus (and DTS, when the
    output is an MKV), and converted to AAC otherwise (FLAC, TrueHD and so on, and DTS in
    an MP4). Converting lossless audio loses the lossless part;
  - picture subtitles (PGS, DVD) are carried only into an MKV; attachments such as fonts
    and cover pictures are not carried over.

### Output format

`--format mkv` (or **Output format** in the window, per job) writes a Matroska file instead of
an MP4. Cutting, re-encoding, chapters, tags, crop and hardware encoding work the same way;
what changes is what the file can hold:

- **DVD and Blu-ray picture subtitles** (VobSub / `dvd_subtitle`, PGS / `hdmv_pgs_subtitle`)
  are carried over with `--subtitles`, each with its language, name and
  default / forced flags. They are cut like the video: a caption that starts inside a removed
  ad is dropped; a PGS caption that was on screen when a kept part begins is shown again at
  its start and cleared where it ended, and one still showing at the end of a kept part is
  cleared there, so nothing is lost or left on screen. A DVD-style caption that begins before a
  cut and lasts into the kept part is dropped. Reading them takes one pass over the whole
  file (minutes for a large film), and a DVD title's are copied as they are. Other picture
  formats (DVB) are still left out, with a note.
- **Text subtitles** are written as SRT (the styling of SSA/ASS subtitles is not kept) and
  the track name is stored as the track's title.
- **DTS audio** is copied untouched (including 7.1 tracks); FLAC, TrueHD and the like are
  still converted to AAC, because the pieces are cut through MPEG-TS, which can't carry them.
- The name ends in `.mkv`; `auto` follows the source (an `.mkv` file gives `.mkv`, other
  files `.mp4`, a DVD `.mkv` only when its subtitles are wanted).

- Files that mark ad breaks with "Advertisement" chapters work as described above. (In
  testing, the removed time matched the ad duration recorded in the file's own metadata.)
- Some recordings are **screen captures of a web player**: the movie sits in a window and
  the page's logo, icons and title bar stay visible in the margins for the whole video.
  This program cannot remove that: it would need cropping, which means re-encoding the
  entire video.
- Such captures may also open with a few seconds of black web page before the first ad,
  so the result still starts with it after the ads are removed. Use `--skip-start` with a
  value just past the end of that part (for example `--skip-start 5` when it ends at
  about 5.0 s) to drop it completely; the nearest keyframe decides where the cut falls, so
  a slightly smaller value can leave about a second of black. Check a file's first
  keyframes with `ffprobe` if the timing differs.
- Files with no chapters and no ads are skipped. A `HasAdvertisements` metadata tag is not
  reliable, so it is not used.

## GUI

```
python3 video_cleanup_gui.py
```

1. Set the **options** you want in the top panel: remove ads (ticked by default; untick it
   to crop, skip or re-encode a video and leave its ads in), keyframe cuts, skip start / skip end
   (tick the box and enter seconds), include subtitles, include subfolders, crop (pixels for the four edges, or **Auto-detect**; **Preview…**
   shows a frame with the crop outlined), re-encode the whole video, max height, codec
   (H.264 / H.265), preset, and quality (CRF). Crop, scaling and H.265 re-encode the whole
   video, and the list then shows its progress.
2. Click **Add files…** or **Add folder…**. Each file's ad marks are checked in the background
   (the **Ad marks** column, amber when a mark looks wrong; click the row for details). (For a DVD, click **Add DVD…**, choose the
   image or folder, and pick the titles, audio track and deinterlacing in the window that
   lists them; each title becomes one item. Crop preview is not available for DVD titles, but
   Auto-detect works.) The chosen items are added to the batch list
   **with a snapshot of those options**, so different items can have different options.
   Folders are expanded into individual files when added.
   You can also **drag and drop**: drop video files or folders anywhere on the window (the
   list gets a red border while they are over it), or a disc image (`.iso`) or a folder
   holding `VIDEO_TS` to read it as a DVD. Other kinds of file are ignored, with a note in
   the log, and nothing is added while a batch is running. The Windows installer includes
   what this needs. On Linux the `.deb` recommends the `tkdnd` package; with a plain Python
   install, `sudo apt install tkdnd` (or `pip install tkinterdnd2`) turns it on. Without
   it the program works as before and the empty-list hint doesn't mention dropping.
   To change one job, click its row (Shift or Ctrl-click selects several rows without opening
   it): the **job options** window shows that job's options and its output name. **Save changes**
   keeps them for that job; **Use the main window's options** copies the main window's current
   values in (the name stays). A job can change until it starts; a running or finished one can't.
3. Optionally choose an **output folder**. Leave it empty to save next to the originals.
4. Click **Start**. The batch runs in a background thread; each row shows Running, Done,
   Skipped or Failed, with a progress bar and a log underneath. Once a few percent
   are done, the line beside the buttons shows a rough **time left** for the whole batch. It
   is a guess from the size of the files and the speed so far, so it moves around, most when
   copy-only files and slow re-encodes are mixed. **Stop after current file** finishes the
   file in progress and cancels the rest. **Stop now** (after a confirmation) ends ffmpeg
   at once, throws away the half-made file and leaves everything not finished in the list
   as Cancelled, ready for the next Start.
   Before each file the program checks there is room for the result and for the temporary
   pieces (about the size of the source for cuts, and 60% of it for a re-encode; a DVD title
   is estimated from its length). A file that won't fit fails at once with a message saying
   how much is needed and how much is free, and the batch goes on.
5. To leave it running unattended, tick **Play a chime** and/or **Quit the program** under
   the Start button. They belong to the program, not to the items in the batch, and you
   can tick them while it runs. The chime plays when the batch ends (a short two-note sound
   made by the program, played with the system's own player). Quit closes the window a
   couple of seconds later, but only if nothing failed, so you don't lose the error
   messages; neither happens if you stopped the batch yourself. Both choices are
   remembered.

The window remembers the last input folder, the output folder and the start/end seconds
in `~/.video_cleanup_gui.json` (on Windows: `%APPDATA%\Video Cleanup\settings.json`). The
option checkboxes always start unchecked.

The **batch list is kept between sessions**. Items that are not finished (waiting,
cancelled, failed, or running when the program stopped, even by a crash or power cut) are
saved after every change in `~/.video_cleanup_batch.json` (on Windows:
`%APPDATA%\Video Cleanup\batch.json`) and come back the next time you start the program,
each with the options it was added with. Finished items are not kept, so a restored list never
repeats finished work. Files that no longer exist are dropped, and the log says how many.
**Clear list** (or removing items) updates the saved list too.
Files in the list that failed or were cancelled run again on the next Start.

The look (white panels, dark-red buttons, thin auto-hiding scrollbars) follows the
mk_ssh project. The window icon is `video_cleanup.png` next to `video_cleanup_gui.py`
(`video_cleanup.ico` is used for the Windows executable).

## Limitations

- **Ad detection relies on chapter markers.** Files with "Advertisement" chapters work.
  Files with no chapters are skipped, and a `HasAdvertisements` metadata tag is not
  reliable, so it is not used. Files that mark ads differently may need a different
  `--pattern` or support that doesn't exist yet.
- **Exact cuts need H.264 video.** Other codecs fall back to keyframe cuts, with a
  warning.
- **Subtitles:** text tracks (for example `mov_text`, SRT, WebVTT) are carried
  over, with their language, name and default / forced / hearing-impaired flags (in an MP4
  the name is stored as the track's handler name, which is what players show). Styling tags
  are simplified. Picture subtitles (DVD, Blu-ray) are carried only into an MKV
  (`--format mkv`); for an MP4 the log names each one it leaves out. An MP4 written by
  ffmpeg always marks its first subtitle track as default, even if the source had no
  default track.
- **Timing precision:** video cuts are frame-exact. Audio is copied, so it is cut on
  audio-frame boundaries (about 21 ms), which is not noticeable. Sync was checked from
  timestamps on H.264/AAC files with chapter-marked ads and by listening to two of them; if you hit a
  file where audio and video drift, please keep it as a test case.
- The output is an `.mp4` unless you choose `.mkv`; other containers are not offered.
- **Not carried over into an MKV either:** attachments (fonts, cover pictures), the 3D second
  view of an MVC file (only the 2D base view is read), audio track names, and FLAC / TrueHD
  audio as lossless (converted to AAC).

## Tests

    python3 -m unittest discover -s tests -v

The tests make their own small videos with ffmpeg (nothing to download) and take about two
minutes. They cover the cuts (frame counts, spacing, sync, chapters, tags), MP4 and MKV
input, crop, automatic crop, scaling, H.265, subtitles, the command line, and the DVD helpers.
Tests that need an optional encoder, or one of the files in `private_samples/`, skip themselves
when it is missing. A workflow runs them on every push.

## Making a release

The version is set in one place: `__version__` in `video_cleanup.py`. It is shown under the
title in the window, printed by `video-cleanup-cli --version`, and used for the installer and
the `.deb`. To release: change it, commit, then tag `v<version>` (for example `v1.7.0`) and
push the tag. The release workflow builds the Windows exe and installer and the `.deb`, and
fails if the tag and `__version__` differ.
Also run `tools/build-deb.sh` to build the same `.deb` locally in `dist/`.

## License

GNU General Public License v3.0. See [LICENSE](LICENSE).
