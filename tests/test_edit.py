import shutil
import subprocess

import pytest

import numpy as np

from talkcut.edit import (
    bit_rate, cues, edl, export, final_cuts, find_fillers, keep_ranges, parse_edl, pause_cuts, plan_cuts, probe_duration, render, shifted, snap_to_silence, srt,
    video_fps,
)


def w(text, start, end):
    return {"text": text, "start": start, "end": end}


WORDS = [w("So", 0.0, 0.5), w("um,", 0.6, 1.0), w("hello", 1.2, 1.5)]


def test_middle_deletion_takes_the_gap_but_leaves_pad():
    assert plan_cuts(WORDS, [1], 2.0) == [(0.55, 1.15)]


def test_leading_and_trailing_deletions_reach_the_file_edges():
    assert plan_cuts(WORDS, [0], 2.0) == [(0.0, 0.55)]
    assert plan_cuts(WORDS, [2], 2.0) == [(1.05, 2.0)]


def test_adjacent_deletions_merge_into_one_cut():
    assert plan_cuts(WORDS, [1, 2], 2.0) == [(0.55, 2.0)]


def test_pad_never_keeps_part_of_a_deleted_word():
    tight = [w("a", 0.0, 0.5), w("b", 0.51, 0.9), w("c", 0.91, 1.3)]
    assert plan_cuts(tight, [1], 1.5) == [(0.51, 0.9)]


def test_everything_deleted_leaves_nothing_to_keep():
    cuts = plan_cuts(WORDS, [0, 1, 2], 2.0)
    assert cuts == [(0.0, 2.0)]
    assert keep_ranges(cuts, 2.0) == []


def test_keep_ranges_is_the_complement():
    assert keep_ranges([(0.55, 1.15)], 2.0) == [(0.0, 0.55), (1.15, 2.0)]
    assert keep_ranges([], 2.0) == [(0.0, 2.0)]


def test_fillers_ignore_case_and_punctuation_but_not_real_words():
    words = [w("Um,", 0, 1), w("UH.", 1, 2), w("umbrella", 2, 3), w("hmm...", 3, 4)]
    assert find_fillers(words) == [0, 1, 3]


def levels(*spans):
    """10 ms loudness frames from (seconds, loud?) spans."""
    return np.concatenate([np.full(round(s / 0.01), 1.0 if loud else 0.0) for s, loud in spans])


# kept word 0-0.5 s, pause, deleted word 0.8-1.2 s, pause, kept word 1.5-2.0 s
SPEECH = levels((0.5, 1), (0.3, 0), (0.4, 1), (0.3, 0), (0.5, 1))


def test_edges_that_land_in_speech_move_to_the_nearest_pause():
    # Timestamps said the first word ended at 0.45 and the last began at 1.6: both too early/late.
    assert snap_to_silence([(0.45, 1.6)], SPEECH) == [(0.55, 1.45)]


def test_edges_already_in_a_pause_stay_put():
    assert snap_to_silence([(0.6, 1.3)], SPEECH) == [(0.6, 1.3)]


def test_snapping_never_moves_an_edge_further_than_max_shift():
    long_word = levels((1.0, 1), (0.5, 0), (0.5, 1))
    assert snap_to_silence([(0.2, 1.2)], long_word) == [(0.2, 1.2)]


def test_snapping_never_brings_back_a_deleted_word():
    # "think . the first one" with only 50 ms gaps around "first"; "the first" is deleted.
    # The planned end (1.2, in the gap before "one") is right; snapping back to the gap
    # between "the" and "first" would quietly un-delete "first".
    audio = levels((0.5, 1), (0.3, 0), (0.1, 1), (0.05, 0), (0.25, 1), (0.05, 0), (0.35, 1))
    words = [w("think", 0.0, 0.5), w("the", 0.8, 0.88), w("first", 0.88, 1.2), w("one", 1.2, 1.5)]
    cuts = plan_cuts(words, [1, 2], 1.6)
    assert cuts == [(0.55, 1.2)]
    assert snap_to_silence(cuts, audio, words) == [(0.55, 1.2)]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_rendered_length_matches_the_kept_ranges(tmp_path):
    src, dst = tmp_path / "tone.wav", tmp_path / "out.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=440:d=3", str(src)], check=True
    )
    render(str(src), str(dst), [(0.0, 1.0), (2.0, 3.0)])
    assert probe_duration(str(dst)) == pytest.approx(2.0, abs=0.01)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_render_handles_more_ranges_than_the_default_open_file_limit(tmp_path):
    # One input per range: 300 ranges is past macOS's default limit of 256 open files.
    # `uv run` raises that limit itself, so this only bites without uv (pip/pipx installs):
    # check with `ulimit -n 256; .venv/bin/python -m pytest`.
    src, dst = tmp_path / "tone.wav", tmp_path / "out.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=440:d=30", str(src)], check=True
    )
    keep = [(k * 0.1, k * 0.1 + 0.05) for k in range(300)]
    render(str(src), str(dst), keep)
    assert probe_duration(str(dst)) == pytest.approx(15.0, abs=0.05)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_video_is_cut_with_the_audio(tmp_path):
    src = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=25:d=4",
         "-f", "lavfi", "-i", "sine=f=440:d=4", "-shortest", "-pix_fmt", "yuv420p", str(src)],
        check=True,
    )
    # Edges between frames (25 fps: every 0.04 s) move to the nearest frame, so the video
    # isn't rounded up per piece and padded.
    render(str(src), str(tmp_path / "out.mp4"), [(0.0, 1.01), (2.0, 2.99)])
    streams = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,duration", "-of", "csv=p=0",
         str(tmp_path / "out.mp4")],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    kinds = {line.split(",")[0]: float(line.split(",")[1]) for line in streams}
    assert set(kinds) == {"video", "audio"}
    assert kinds["video"] == pytest.approx(2.0, abs=0.05)
    assert kinds["audio"] == pytest.approx(2.0, abs=0.05)

    # Asking for an audio file from a video keeps just the sound.
    render(str(src), str(tmp_path / "out.m4a"), [(0.0, 1.0)])
    assert not video_fps(str(tmp_path / "out.m4a"))


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_export_keeps_the_source_bit_rate(tmp_path):
    # ffmpeg's own default made a 256 kb/s mono mp3 into 64 kb/s.
    src, dst = tmp_path / "talk.mp3", tmp_path / "out.mp3"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=440:d=3", "-b:a", "256k", str(src)],
        check=True,
    )
    render(str(src), str(dst), [(0.0, 1.0), (2.0, 3.0)])
    assert bit_rate(str(dst), "a") == 256_000


def test_subtitles_leave_out_deleted_words_and_shift_past_cuts():
    words = [w("Hello", 0.0, 0.5), w("um,", 1.0, 1.4), w("world.", 2.0, 2.5), w("Next", 2.6, 3.0)]
    cuts = [(0.55, 1.95)]  # "um," and the silence around it
    lines = cues(words, [1], cuts)
    assert [text for _, _, text in lines] == ["Hello world.", "Next"]
    (a1, b1, _), (a2, b2, _) = lines
    assert (a1, b1) == (0.0, pytest.approx(1.1))  # "world." ends at 2.5 - 1.4
    assert a2 == pytest.approx(1.2)
    assert shifted(1.0, cuts) == pytest.approx(0.55)  # inside a cut: lands on the joint


def test_subtitles_break_at_long_pauses_and_length():
    words = [w("one", 0.0, 0.3), w("two", 3.0, 3.3)] + [w("word", 4 + k * 0.1, 4.05 + k * 0.1) for k in range(30)]
    lines = cues(words, [], [])
    assert lines[0][2] == "one"  # 2.7 s of silence ends the cue
    assert all(len(text) <= 84 for _, _, text in lines)


def test_srt_format():
    assert srt([(0.0, 1.5, "Hi."), (3723.004, 3724.0, "Bye.")]) == (
        "1\n00:00:00,000 --> 00:00:01,500\nHi.\n\n"
        "2\n01:02:03,004 --> 01:02:04,000\nBye.\n"
    )


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_export_writes_matching_subtitles_and_transcript(tmp_path):
    src = tmp_path / "talk.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=440:d=3", str(src)], check=True
    )
    project = {"duration": 3.0, "deleted": [1],
               "words": [w("So,", 0.0, 0.4), w("uh,", 1.0, 1.3), w("hi.", 2.0, 2.4)]}
    export(project, str(src), str(tmp_path / "talk.edited.wav"))
    assert (tmp_path / "talk.edited.txt").read_text() == "So, hi.\n"
    assert "So, hi." in (tmp_path / "talk.edited.srt").read_text()


def test_long_pauses_shrink_to_the_cap_and_short_ones_stay():
    words = [w("a", 0.5, 1.0), w("b", 3.0, 3.5), w("c", 3.8, 4.0)]
    # 2 s pause -> 0.7 s (0.35 each side); 0.3 s pause untouched; 0.5 s of lead-in and 1 s of
    # tail -> 0.35 s each.
    assert pause_cuts(words, [], 5.0, 0.7) == [(0.0, 0.15), (1.35, 2.65), (4.35, 5.0)]


def test_pauses_next_to_deleted_words_are_left_to_the_deletion():
    words = [w("a", 0.0, 0.5), w("um", 1.5, 1.7), w("b", 3.0, 3.5)]
    assert pause_cuts(words, [1], 3.5, 0.7) == []


def test_a_pause_with_sound_in_it_is_not_shortened():
    # Whisper's words say 2 s of silence, but the audio has speech in the middle: speech the
    # transcript missed must not be cut.
    words = [w("a", 0.0, 0.5), w("b", 2.5, 3.0)]
    loud = levels((0.5, 1), (0.6, 0), (0.6, 1), (0.8, 0), (0.5, 1))
    quiet = levels((0.5, 1), (2.0, 0), (0.5, 1))
    assert pause_cuts(words, [], 3.0, 0.7, loud) == []
    assert pause_cuts(words, [], 3.0, 0.7, quiet) == [(0.85, 2.15)]


def test_final_cuts_merge_deletions_and_pauses():
    words = [w("a", 0.0, 0.5), w("b", 2.5, 3.0), w("um", 3.1, 3.3), w("c", 3.4, 3.9)]
    project = {"words": words, "deleted": [2], "duration": 3.9, "max_pause": 0.7}
    assert final_cuts(project) == [(0.85, 2.15), (3.05, 3.35)]


def test_edit_list_plays_the_kept_ranges_back_to_back():
    text = edl([(0.0, 1.5), (2.0, 2.5), (3.0, 3.01)], "/x/talk.mp3")
    events = [line.split() for line in text.splitlines() if line[:3].isdigit()]
    assert len(events) == 2  # 10 ms is less than a frame: dropped
    (n1, reel, track, kind, *t1), (n2, _, _, _, *t2) = events
    assert (n1, reel, track, kind) == ("001", "AX", "AA", "C")
    assert t1 == ["00:00:00:00", "00:00:01:15", "01:00:00:00", "01:00:01:15"]
    assert t2 == ["00:00:02:00", "00:00:02:15", "01:00:01:15", "01:00:02:00"]
    assert "* FROM CLIP NAME: talk.mp3" in text


def test_edit_list_counts_from_the_camera_timecode():
    text = edl([(1.0, 2.0)], "clip.mov", fps=25, start="10:00:00:00")
    event = next(line for line in text.splitlines() if line.startswith("001"))
    assert event.split()[2:6] == ["AA/V", "C", "10:00:01:00", "10:00:02:00"]


def test_edit_list_round_trips_to_the_kept_ranges():
    keep = [(0.0, 1.5), (2.0, 2.5), (3.0, 3.01)]
    events = parse_edl(edl(keep, "/x/talk.mp3"))
    # the 10 ms range is less than a frame and dropped, as in test_edit_list_plays_the_kept_ranges_back_to_back
    assert [(e["src_in"], e["src_out"]) for e in events] == [(0, 45), (60, 75)]
    assert [(e["rec_in"], e["rec_out"]) for e in events] == [(108000, 108045), (108045, 108060)]
    assert [e["clip"] for e in events] == ["talk.mp3", "talk.mp3"]
    assert [e["track"] for e in events] == ["AA", "AA"]


def test_edit_list_round_trips_with_camera_timecode_and_video_track():
    events = parse_edl(edl([(1.0, 2.0)], "clip.mov", fps=25, start="10:00:00:00"), fps=25)
    assert len(events) == 1
    event = events[0]
    assert (event["src_in"], event["src_out"]) == (900025, 900050)  # 10 h + 1 s / 2 s at 25 fps
    assert (event["rec_in"], event["rec_out"]) == (90000, 90025)  # record starts at 01:00:00:00
    assert event["track"] == "AA/V" and event["clip"] == "clip.mov"


def test_parse_edl_rejects_malformed_input():
    with pytest.raises(ValueError):
        parse_edl("001  AX       AA    C        00:00:00:00 00:00:01:15 01:00:00:00\n")
    with pytest.raises(ValueError):
        parse_edl("001  AX       AA    X        00:00:00:00 00:00:01:15 01:00:00:00 01:00:01:15\n")
    with pytest.raises(ValueError):
        parse_edl("001  AX       AA    C        00:00:00:99 00:00:01:15 01:00:00:00 01:00:01:15\n")
    with pytest.raises(ValueError):
        parse_edl("* FROM CLIP NAME: talk.mp3\n")
