# Finding ads in a video file: signals and approach

Video Cleanup normally cuts at chapter marks that the file already has. This note covers what it
does when the marks are missing or wrong: which properties of a file tell an ad from the film,
how strong each one is, and how they are combined. About fifteen signals exist; around six are
strong; none works alone.

## Picture

| Signal | Strength | Notes |
|---|---|---|
| Frame geometry (pillarbox, letterbox, effective aspect ratio) | Very strong when it applies | Exact to the frame. Useless when film and ads share a frame shape. |
| Black or fade frames | Medium | The classic broadcast signal. Streaming splices rarely leave them, so use it as supporting evidence. |
| Cut rate (shot length statistics) | Good over a window of 10 s or more | Ads: shots of 1 to 2 s. Films and shows: much longer. Weak at the exact boundary. |
| Source "look": grain, sharpness, resolution, colour range | Medium to good | A grainy older film next to clean HD ads is obvious. |
| Frame-rate cadence (24p pulldown vs 30/60 fps) | Medium | Only if the file preserved the cadence. |
| Logos and network bugs | Medium | A watermark present in the content and absent in ads, or the reverse. |
| Text on screen (OCR) | Medium | URLs, phone numbers, app badges, legal fine print. |

## Audio

| Signal | Strength | Notes |
|---|---|---|
| Silence gaps (about 0.1 to 0.5 s of digital silence) | Medium | Often at the seams, but a show has many by itself (about 100 an hour in one test): useful only together with black frames. |
| Loudness jump (LUFS, dynamic range) | Weak to strong | Ads are often mastered louder, but a film with a wide dynamic range hides it. In one test the ads were only about 4 LU louder and a loudness threshold mislabelled a third of the film. |
| Channel layout, sample rate, noise floor | Medium | A stereo ad inside a 5.1 film; different room tone. |
| Music/speech balance, voice embeddings | Medium | Ads lean on music, jingles and a narrator. |
| Audio fingerprints (Chromaprint) | Very strong for repeats | The same ad plays again and again, in other recordings too. |

## Stream structure (only if the file was not re-encoded)

SPS/PPS or resolution changes, GOP and keyframe pattern, bitrate jumps, encoder settings in the
stream, timestamp discontinuities, SCTE-35 cue-outs in transport streams, chapters, and
caption or subtitle tracks that stop during ads. A screen recording, or any re-encoded file,
loses nearly all of these.

## Structure and timing

- Ad lengths come in 15, 30, 60 and 90 s; a break is a sum of them.
- Pre-rolls sit at 0:00; breaks come roughly every 7 to 15 minutes. Content segments often
  begin with a recap and end on a fade.
- If the content length is known, the leftover time is the ad time.

## What Video Cleanup does

**1. Check the marks that exist.** Around each place where an ad starts or ends (30 s either side)
it looks for a stretch where the picture is black and the sound silent at the same time. A mark
within 2 s of one is confirmed; a mark with such a seam a few seconds away is flagged with the
distance; a file with no seam near any mark is reported as unverifiable, not wrong. In a test
with marks that were 12 to 14 s early at two breaks, it flagged exactly those two and confirmed
the five good ones. It reads only the stretches around the marks, so it takes seconds.

**2. Let a person check and edit.** The review window shows the breaks on a timeline with the
frames just before and after each edge, so any proposal (from the marks, a detector or by hand)
is checked by eye before anything is cut. A mistake costs film, which is worse than leaving
an ad in, so nothing is cut automatically from a guess.

**3. Detect breaks in a file without marks** (on request: it reads every frame, so a film takes
a few minutes). The file is split at the middle of each black, silent seam. A stretch whose shots
change much faster than the rest of the file (at least 3.5 cuts per 10 s and 2.5 times the file's
median) is taken as an ad; neighbouring ad-like stretches are joined, a short ordinary stretch
between two is taken in, and results shorter than 15 s or longer than 7 minutes are dropped.
On a labelled 92-minute broadcast recording with four breaks it found four of the five breaks (it
missed a two-second tail) with the edges within 0.6 s, and it found none in four ad-free
episodes of another show. That is one labelled file: the thresholds were tuned on it.

**4. Recognise ads seen before.** The Chromaprint fingerprint of a file's sound (one 32-bit number
about every 0.12 s) is the same for the same ad even when the file was re-encoded at another
resolution and bitrate. Ads from files the user has cut are remembered as fingerprints, and any
later file is searched for them: a stretch of at least 5 s whose fingerprints agree is a known
ad. Fingerprinting a film's sound takes seconds. Two captures of the same film from different
sources shared many ads: nine matches in each direction, all inside the other file's ad
regions and none in the 90 minutes of film. Only ads that were confirmed (by the person, or by
marks the check confirmed) are remembered, because a wrong mark would teach the library to
recognise the film itself as an ad.

## What was not used, and could be

- Frame geometry. It is exact where film and ads differ in shape, but only then.
- Loudness, length quantisation (15/30/60 s), logos and on-screen text.
- Video fingerprints to recognise repeated ads by picture (ffmpeg's `signature` filter), for files
  whose sound differs.

## Evaluating a detector

Keep a file whose ad boundaries are known to the frame, and measure each signal against them
separately before combining: how well it separates ad from film (error rate at a threshold) and
how close its change-point lands to each true boundary. Then check the combination on files
that have no ads at all, which is where false positives show. A useful way to label a file
whose film has a different frame shape from its ads is the side bars: sample the leftmost
strip of the frame, and the frames where its maximum luma is near black are the film.

```
ffmpeg -ss START -t 60 -i FILE -vf "fps=10,crop=60:600:0:60,signalstats,\
metadata=print:key=lavfi.signalstats.YMAX:file=out.txt" -an -f null -
```

(for a 1280x720 file: the strip is the leftmost 60 pixels, well inside the bar). One more
lesson from such a file: marks written by hand or taken from a web page can be off by more than
10 s at a break, so even good metadata needs a picture-based check of the boundary.
