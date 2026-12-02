"""Deleted words -> cut ranges -> rendered audio (and video, if the file has it).

All cut decisions live here. The editor only sends the indices of deleted words, so preview
and export can never disagree about what gets removed.
"""

import bisect
import mimetypes
import os
import re
import subprocess
import tempfile

FILLERS = {"um", "umm", "uh", "uhh", "uhm", "erm", "er", "ah", "hmm", "mm", "mhm"}
PAD = 0.05  # seconds of silence kept next to a surviving word, so cuts don't clip it
FADE = 0.01  # fade at each joint; hides the click a hard cut makes
FRAME = 0.01  # seconds per loudness frame used for snapping


def find_fillers(words):
    """Indices of words that are filler sounds, ignoring case and punctuation."""
    return [i for i, w in enumerate(words) if re.sub(r"[^\w]", "", w["text"].lower()) in FILLERS]


def plan_cuts(words, deleted, duration, pad=PAD):
    """Turn deleted word indices into (start, end) ranges to remove, in seconds.

    Each run of adjacent deleted words becomes one cut, which also takes the silence around
    it. `pad` seconds of that silence are left next to the surviving neighbours, but the pad
    never reaches into a deleted word: if the gap is tighter than the pad, the cut starts or
    ends exactly at the deleted word.
    """
    deleted = set(deleted)
    cuts = []
    i, n = 0, len(words)
    while i < n:
        if i not in deleted:
            i += 1
            continue
        j = i
        while j < n and j in deleted:
            j += 1
        start = min(words[i - 1]["end"] + pad, words[i]["start"]) if i > 0 else 0.0
        end = max(words[j]["start"] - pad, words[j - 1]["end"]) if j < n else duration
        if end > start:
            cuts.append((round(start, 3), round(end, 3)))
        i = j
    return cuts


def frame_levels(samples, sr=16000):
    """RMS loudness per FRAME of mono samples."""
    import numpy as np

    hop = int(sr * FRAME)
    n = len(samples) // hop
    return np.sqrt((samples[: n * hop].reshape(n, hop) ** 2).mean(axis=1))


def quiet_frames(levels):
    """Which 10 ms frames are quiet: below 5% of the 95th-percentile level."""
    import numpy as np

    # ponytail: "quiet" is relative to the loud end of the file. Fine for clean podcast audio;
    # noisy rooms need a noise-floor estimate instead (M3).
    return levels < 0.05 * np.percentile(levels, 95)


def pause_cuts(words, deleted, duration, max_pause, levels=None):
    """Cuts that shorten every pause between two kept words to `max_pause` seconds, leaving
    half on each side. The start and end of the file keep half too.

    Only gaps between neighbouring words that are both kept: a gap next to a deleted word is
    already cut with it. With `levels`, a pause is shortened only if the audio there is quiet
    throughout, so speech Whisper left out of the transcript is never cut.
    """
    deleted, half = set(deleted), max_pause / 2
    quiet = quiet_frames(levels) if levels is not None and len(levels) else None
    gaps = [(-half, words[0]["start"])] if words and 0 not in deleted else []
    gaps += [(a["end"], b["start"]) for i, (a, b) in enumerate(zip(words, words[1:]))
             if i not in deleted and i + 1 not in deleted]
    if words and len(words) - 1 not in deleted:
        gaps.append((words[-1]["end"], duration + half))
    out = []
    for a, b in gaps:
        a, b = max(a + half, 0.0), min(b - half, duration)
        if b - a < FRAME:
            continue
        if quiet is not None and not quiet[round(a / FRAME) : round(b / FRAME)].all():
            continue
        out.append((round(a, 3), round(b, 3)))
    return out


def merge(cuts):
    out = []
    for a, b in sorted(cuts):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def snap_to_silence(cuts, levels, words=(), pad=PAD, min_pause=0.04, max_shift=0.3,
                    tolerance=0.1):
    """Move cut edges that land in sound to the nearest pause in the audio.

    Whisper's word timestamps are often 100-250 ms off, so a cut planned from them can clip
    the start or end of a word that should survive. An edge next to a kept word is moved
    into the nearest run of at least `min_pause` quiet frames, `pad` seconds from the speech,
    and never more than `max_shift` seconds from where it was planned.

    Snapping must not undo the edit: with `words` given, an edge never moves so far that it
    would keep more than `tolerance` seconds of a deleted word's timestamped span. When words
    run together with no usable pause, the planned edge wins.
    """
    import numpy as np

    n = len(levels)
    if not n:
        return cuts
    mids = [(x["start"] + x["end"]) / 2 for x in words]
    quiet = quiet_frames(levels)
    run, lim = round(min_pause / FRAME), round(max_shift / FRAME)

    def is_pause(k):  # frames k .. k+run-1 are all quiet
        return k >= 0 and k + run <= n and bool(quiet[k : k + run].all())

    out = []
    for a, b in cuts:
        ka, kb = round(a / FRAME), round(b / FRAME)
        inside = words[bisect.bisect_right(mids, a) : bisect.bisect_left(mids, b)]  # deleted
        a_max = round((inside[0]["start"] + tolerance) / FRAME) if inside else kb
        b_min = round((inside[-1]["end"] - tolerance) / FRAME) if inside else ka
        if ka > 0 and not is_pause(ka):  # kept word still sounding at the cut start
            for k in range(ka + 1, min(ka + lim, kb, a_max) + 1):
                if is_pause(k):
                    e = k
                    while e < n and quiet[e]:
                        e += 1
                    a = min(k * FRAME + pad, e * FRAME)
                    break
        if kb < n and not is_pause(kb - run):  # next kept word already started
            for k in range(kb - 1, max(kb - lim, ka, b_min) - 1, -1):
                if is_pause(k - run):
                    s = k - run
                    while s > 0 and quiet[s - 1]:
                        s -= 1
                    b = max(k * FRAME - pad, s * FRAME)
                    break
        if b > a:
            out.append((round(a, 3), round(b, 3)))
    return out


def final_cuts(project, levels=None):
    """The cuts preview and export both use: planned from words, snapped to pauses."""
    words = project["words"]
    cuts = plan_cuts(words, project["deleted"], project["duration"])
    cuts = snap_to_silence(cuts, levels, words) if levels is not None else cuts
    if project.get("max_pause"):  # already in silence: nothing to snap
        cuts = merge(cuts + pause_cuts(words, project["deleted"], project["duration"],
                                       project["max_pause"], levels))
    return cuts


def keep_ranges(cuts, duration):
    """The complement of `cuts` within [0, duration]."""
    keep, t = [], 0.0
    for a, b in cuts:
        if a > t:
            keep.append((t, a))
        t = max(t, b)
    if t < duration:
        keep.append((t, duration))
    return keep


def edited_path(media):
    base, ext = os.path.splitext(media)
    return f"{base}.edited{ext}"


def export(project, media, dst, levels=None):
    """Render a project's edits, with subtitles (.srt) and a plain transcript (.txt) next to
    it that match the result. Returns the length of the result in seconds."""
    cuts = final_cuts(project, levels)
    keep = keep_ranges(cuts, project["duration"])
    render(media, dst, keep)
    lines = cues(project["words"], project["deleted"], cuts)
    base = os.path.splitext(dst)[0]
    with open(base + ".srt", "w", encoding="utf-8") as f:
        f.write(srt(lines))
    with open(base + ".txt", "w", encoding="utf-8") as f:
        f.write("".join(text + "\n" for _, _, text in lines))
    return sum(b - a for a, b in keep)


def shifted(t, cuts):
    """Where time t of the source lands in the edited file."""
    return t - sum(min(b, t) - a for a, b in cuts if a < t)


def cues(words, deleted, cuts, max_chars=84, max_secs=7.0, max_gap=1.0):
    """Surviving words grouped into subtitles, as (start, end, text) in the edited file's time.

    A cue ends at the end of a sentence, before it would pass two 42-character lines or 7 s,
    and at a pause longer than `max_gap`, so a subtitle doesn't stay up through silence.
    """
    deleted = set(deleted)
    out, cur = [], []

    def close():
        if cur:
            text = " ".join(w["text"].strip() for w in cur)
            out.append((shifted(cur[0]["start"], cuts), shifted(cur[-1]["end"], cuts), text))
            cur.clear()

    for i, w in enumerate(words):
        if i in deleted:
            continue
        if cur:
            length = sum(len(x["text"].strip()) + 1 for x in cur) + len(w["text"].strip())
            gap = shifted(w["start"], cuts) - shifted(cur[-1]["end"], cuts)
            span = shifted(w["end"], cuts) - shifted(cur[0]["start"], cuts)
            if length > max_chars or span > max_secs or gap > max_gap:
                close()
        cur.append(w)
        if w["text"].strip().rstrip("\"')").endswith((".", "?", "!")):
            close()
    close()
    return out


def srt(lines):
    def stamp(t):
        ms = round(t * 1000)
        return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"

    return "\n".join(
        f"{k}\n{stamp(a)} --> {stamp(b)}\n{text}\n" for k, (a, b, text) in enumerate(lines, 1)
    )


def start_timecode(path):
    """The timecode a camera stamped on the file's first frame ("01:00:00:00"), or None.
    An edit list's source times have to count from it or the editor can't link the clip."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format_tags=timecode:stream_tags=timecode",
         "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    return next((t for t in out if t), None)


def edl(keep, clip, fps=None, start="00:00:00:00"):
    """A CMX 3600 edit list that plays the `keep` ranges of `clip` back to back from 01:00:00:00.

    Times are in frames: the video's rate, or 30 per second for audio, so a cut can be up to
    half a frame (17 ms at 30 fps) from where talkcut renders it. `start` is the source's own
    start timecode. Caveat: non-drop-frame only; a drop-frame source (29.97 fps with ";" in
    its timecode) would need drop-frame counting.
    """
    rate = fps or 30
    nominal = round(rate)

    def tc(frames):
        f = frames % nominal
        s = frames // nominal
        return f"{s // 3600:02}:{s // 60 % 60:02}:{s % 60:02}:{f:02}"

    h, m, sec, f = (int(x) for x in re.split(r"[:;.]", start))
    offset = ((h * 60 + m) * 60 + sec) * nominal + f
    track = "AA/V" if fps else "AA"
    lines = [f"TITLE: {os.path.splitext(os.path.basename(clip))[0]}", "FCM: NON-DROP FRAME", ""]
    rec, n = 3600 * nominal, 0
    for a, b in keep:
        fa, fb = round(a * rate), round(b * rate)
        if fb <= fa:
            continue
        n += 1
        lines += [
            f"{n:03}  AX       {track:<5} C        {tc(offset + fa)} {tc(offset + fb)} "
            f"{tc(rec)} {tc(rec + fb - fa)}",
            f"* FROM CLIP NAME: {os.path.basename(clip)}",
            "",
        ]
        rec += fb - fa
    return "\n".join(lines)


def parse_edl(text, fps=None):
    """Parse a CMX 3600 edit list back into its events.

    The inverse of :func:`edl`: each event is a dict with the reel, track, the
    source in/out and record in/out as frame counts, and the clip name from
    the ``* FROM CLIP NAME:`` comment line (``None`` when absent). Timecodes
    are counted at ``fps`` (or 30 for audio), the same nominal rate :func:`edl`
    writes. Raises :class:`ValueError` on a line that is not a well-formed
    CMX 3600 event, so a malformed or hand-edited list fails loudly instead
    of silently shifting the cuts.
    """
    nominal = round(fps or 30)

    def frames(tc):
        parts = re.split(r"[:;.]", tc)
        if len(parts) != 4 or not all(p.isdigit() for p in parts):
            raise ValueError(f"bad timecode: {tc!r}")
        h, m, s, f = (int(p) for p in parts)
        if m >= 60 or s >= 60 or f >= nominal:
            raise ValueError(f"timecode out of range: {tc!r}")
        return ((h * 60 + m) * 60 + s) * nominal + f

    events = []
    for line in text.splitlines():
        if line.startswith("* FROM CLIP NAME:"):
            if not events:
                raise ValueError(f"clip comment with no preceding event: {line!r}")
            events[-1]["clip"] = line.split(":", 1)[1].strip()
            continue
        if not line[:3].isdigit():
            continue
        fields = line.split()
        if len(fields) != 8 or fields[3] != "C":
            raise ValueError(f"malformed EDL event line: {line!r}")
        n, reel, track, _kind, src_in, src_out, rec_in, rec_out = fields
        events.append({
            "number": int(n), "reel": reel, "track": track,
            "src_in": frames(src_in), "src_out": frames(src_out),
            "rec_in": frames(rec_in), "rec_out": frames(rec_out),
            "clip": None,
        })
    return events


def probe_duration(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True,
    )
    return float(out.stdout.strip())


def video_fps(path):
    """Frame rate of `path`'s video stream, or None if it has none. `V` skips cover art,
    which mp3s often carry."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "V", "-show_entries",
         "stream=avg_frame_rate", "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    if not out or out[0] == "0/0":
        return None
    num, den = map(int, out[0].split("/"))
    return num / den


def bit_rate(path, stream):
    """Bit rate of the first `stream` ("a" or "V") in `path`, or None if the container
    doesn't say (mkv and webm often don't)."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", f"{stream}:0", "-show_entries",
         "stream=bit_rate", "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return int(out) if out.isdigit() else None


def _allow_open_files(n):
    """ffmpeg opens the source once per kept range; macOS shells default to 256 open files."""
    try:
        import resource
    except ImportError:  # Windows: no rlimit, and its default handle limit is much higher
        return
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft != resource.RLIM_INFINITY and soft < n:
        cap = n if hard == resource.RLIM_INFINITY else min(n, hard)
        resource.setrlimit(resource.RLIMIT_NOFILE, (cap, hard))


def render(src, dst, keep, fade=FADE):
    """Write the `keep` ranges of `src` back to back into `dst`, fading each joint.

    Each range is its own input, seeked with -ss/-t, so ffmpeg decodes every part of the file
    once. (One `atrim` branch per range on a single input made ffmpeg hand every decoded frame
    to every branch: 72 s for a 57-minute episode with 93 ranges, against 18 s this way and a
    15 s floor for re-encoding the mp3 with no cuts at all.)

    Video is cut at the same points, without fades (a jump cut), unless dst is an audio
    format. The output format follows dst's extension, at the source's bit rate (ffmpeg's
    defaults turned a 256 kb/s mp3 into 64 kb/s). Needs ffmpeg 7 or newer (the graph is passed
    as a file with `-/filter_complex`, so hundreds of cuts don't hit argument-length limits).
    """
    fps = None if (mimetypes.guess_type(dst)[0] or "").startswith("audio/") else video_fps(src)
    if fps:
        # Video pieces are whole frames. Cut on frame boundaries, or each piece rounds up by up
        # to a frame and the audio is padded to match: 39.6 s instead of 36.3 s for 110 cuts.
        # ponytail: assumes a constant frame rate; variable-rate phone video can still be off
        # by a frame per cut.
        keep = [(round(a * fps) / fps, round(b * fps) / fps) for a, b in keep]
    keep = [(a, b) for a, b in keep if b - a >= 2 * fade]
    if not keep:
        raise ValueError("nothing left to export: every word is deleted")
    video = fps is not None
    args, parts, labels = ["ffmpeg", "-v", "error", "-y"], [], []
    for k, (a, b) in enumerate(keep):
        d = b - a
        args += ["-ss", f"{a:.3f}", "-t", f"{d:.3f}", "-i", src]
        parts.append(f"[{k}:a]afade=t=in:d={fade},afade=t=out:st={d - fade:.3f}:d={fade}[a{k}]")
        if video:
            parts.append(f"[{k}:v]setpts=PTS-STARTPTS[v{k}]")
        labels.append(f"[v{k}][a{k}]" if video else f"[a{k}]")
    v = int(video)
    outs = "[vout][out]" if video else "[out]"
    graph = ";".join(parts) + f";{''.join(labels)}concat=n={len(labels)}:v={v}:a=1{outs}"
    _allow_open_files(len(keep) + 64)

    # Lossless outputs (wav, flac) ignore -b. 320 kb/s is the mp3 maximum; a wav source
    # (706 or 1411 kb/s) exported as mp3 or m4a gets that.
    quality = []
    if a_rate := bit_rate(src, "a"):
        quality += ["-b:a", str(min(a_rate, 320_000))]
    if video and (v_rate := bit_rate(src, "V")):
        quality += ["-b:v", str(v_rate)]

    with tempfile.NamedTemporaryFile("w", suffix=".ffgraph", delete=False) as f:
        f.write(graph)
    try:
        r = subprocess.run(
            args + ["-/filter_complex", f.name]
            + (["-map", "[vout]"] if video else []) + ["-map", "[out]"] + quality + [dst],
            capture_output=True, text=True,
        )
    finally:
        os.unlink(f.name)
    if r.returncode:
        raise RuntimeError(f"ffmpeg failed: {r.stderr.strip()}")
