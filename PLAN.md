# talkcut: execution plan

Brief: [SPEC.md](SPEC.md). Question:

> Can a fully local transcript editor on a 16 GB Apple-silicon laptop make clean edits to an
> hour-long podcast fast enough to replace a paid cloud editor for that job?

## Progress (2026-11-09)

| Milestone | State |
| --- | --- |
| M1 core loop | **Done.** Transcribe, edit, preview, export, headless filler removal, snapping to pauses; checked on a real 59-min podcast |
| M2 long episodes | **Mostly done.** 59 min: transcribe 153 s, editor responsive at 10,755 words, export 18–19 s. Other model sizes not timed |
| M3 edit quality | **Started.** Hotwords: 3 → 17 fillers on a 5-min excerpt; cut-neighbour check 31/34 snapped vs 28/34 unsnapped; detection deterministic but window-sensitive (8 of 21 spots stable). No labelled ground truth yet |
| M4 video and hand-off | Not started |

## Layout

```text
talkcut/
  talkcut/
    edit.py        deleted words -> cut ranges; filler detection; ffmpeg render
    transcribe.py  faster-whisper -> transcript JSON with word timestamps
    server.py      localhost server: editor page, media with range requests, JSON API
    cli.py         `talkcut file` opens the editor; `--remove-fillers -o out` runs headless
    web/index.html the editor
  tests/  docs/
```

## Milestones

### M1 — Core loop
- [x] Cut planner: runs of deleted words become cut ranges, padded and clamped.
- [x] ffmpeg render with short fades at each joint; output length matches the plan.
- [x] Transcription with word timestamps, cached next to the media file.
- [x] Editor: select and delete, undo, preview skips cuts, export.
- [x] Edits saved on every change (checked: survive a page reload).
- [x] Headless filler removal.
- [x] Snap cut edges to pauses; never bring back a deleted word. *Added: not in the original
      plan. Whisper timestamps were up to ~220 ms off and clipped surviving words.*
- [x] End-to-end run on a synthetic clip (macOS `say`), timings in README.
- [x] End-to-end run on a real recording (NASA podcast ep. 440, README).

### M2 — Long episodes
- [x] 60-minute episode, `base`: 180 s for 59 min, 2.5 GB peak.
- [ ] Same for `tiny` and `small`.
- [x] Apple GPU (MPS, ctranslate2 4.9.0): 1.3–2.8× faster on the 5-min excerpt but dropped 64
      words of speech every run. *Staying on CPU; re-check when MPS leaves experimental.*
- [x] Transcription progress in the UI instead of a blocking request (background thread + polling).
- [x] Editor stays responsive with ~10k words. *Selection was 4.2 s for 2,000 words; now 0.2 ms.*
- [x] Export an hour with ~100 cuts: 18–19 s. *Was 72 s; one seeked input per range.*
- [x] Export at the source's bit rate. *ffmpeg's defaults made a 256 kb/s mp3 into 64 kb/s
      (mono) or 128 kb/s (stereo), and raised a 96 kb/s one to 128 kb/s.*

### M3 — Edit quality
- [x] Filler counts: plain 0, initial prompt 3, hotwords 17 on the same 5-min excerpt.
      *The prompt only conditions the first 30 s window; replaced by hotwords.*
- [x] Cut-neighbour check (`bench/real_clip.py`): snapped 31/34, unsnapped 28/34.
- [x] Recover speech Whisper skipped. *Found while testing MPS: the CPU transcript of the full
      episode had 9 stretches (~73 s) of speech with no words. `fill_gaps` re-transcribes them:
      232-240 words back, 0 stretches left, +9% time.*
- [ ] Hand-label fillers in one clip to measure recall and precision properly.
- [x] Find out why the same excerpt gave 17 fillers, then 23. *Not randomness: the same
      samples always give the same transcript. Inaudible changes shift Whisper's 30 s windows;
      six such versions found 21 spots, only 8 by all (`bench/stability.py`).*
- [ ] Decide on two-pass union detection, once the labelled clip says whether the extra spots
      are real.
- [ ] Listening test: fades vs crossfades at joints.
- [x] Optional pause shortening (cap silences at N ms) (#6). *Only where the audio is quiet: on
      the hour, timestamps showed 145 s of pauses over 1 s and 22 s of it was silent. 5-min
      excerpt at 0.7 s: 2.7 s shorter.*

### M4 — Video and hand-off
- [x] Cut video with the same plan. *Cut points snap to frames: without it every piece rounded
      up to whole frames and 110 cuts made a test video 3.3 s too long. The editor shows the
      picture.*
- [ ] Export an edit list (EDL or FCPXML) instead of rendering. *CMX 3600 EDL written with
      `--edl` (#5); not yet checked by importing into an editor. FCPXML not started.*
- [x] Subtitles (.srt) and a plain transcript (.txt) with every export, timed to the edited file
      (#12). *99 of 100 cues within Whisper's timestamp error on the 5-min excerpt.*
- [x] Install with one command: `uv tool install git+https://github.com/Dhruv-Sharma29/talkcut`
      (checked from a clean tool dir). PyPI and Homebrew later.
