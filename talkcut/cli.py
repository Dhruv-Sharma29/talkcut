import argparse
import os
import shutil
import sys

from . import edit
from .transcribe import load_audio, load_or_transcribe, project_path, save


def show_progress(p):
    print(f"\rtranscribing {p:4.0%}", end="", file=sys.stderr, flush=True)


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="talkcut", description="Edit spoken audio by editing its transcript."
    )
    ap.add_argument("media", help="audio or video file to edit (never modified)")
    ap.add_argument("--model", default="base",
                    help="Whisper model: tiny, base, small, medium, large-v3 (default: base)")
    ap.add_argument("--remove-fillers", action="store_true",
                    help="delete um/uh/etc. and export, without opening the editor")
    ap.add_argument("--max-pause", type=int, metavar="MS",
                    help="shorten pauses longer than MS milliseconds (e.g. 700) and export, "
                         "without opening the editor")
    ap.add_argument("--edl", metavar="FILE",
                    help="write the cuts as a CMX 3600 edit list for Resolve, Premiere etc. "
                         "instead of rendering")
    ap.add_argument("-o", "--out", help="output file (default: <name>.edited.<ext>)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true", help="don't open the editor page")
    args = ap.parse_args(argv)

    media = os.path.abspath(args.media)
    if not os.path.isfile(media):
        ap.error(f"no such file: {args.media}")
    if not shutil.which("ffmpeg"):
        ap.error("ffmpeg not found; install it first (macOS: brew install ffmpeg)")
    if os.path.exists(project_path(media)):
        print(f"using saved transcript {os.path.basename(project_path(media))} "
              "(delete it to transcribe again)", file=sys.stderr)

    if args.max_pause is not None and not 200 <= args.max_pause <= 10000:
        ap.error("--max-pause must be between 200 and 10000 ms")
    if not (args.remove_fillers or args.max_pause or args.edl):
        from .server import serve

        try:
            serve(media, args.model, args.port, open_browser=not args.no_browser)
        except OSError as e:
            ap.error(f"can't listen on port {args.port} ({e.strerror}); try --port")
        return

    project = load_or_transcribe(media, args.model, on_progress=show_progress)
    print(file=sys.stderr)
    fillers = edit.find_fillers(project["words"]) if args.remove_fillers else []
    project["deleted"] = sorted(set(project["deleted"]) | set(fillers))
    if args.max_pause:
        project["max_pause"] = args.max_pause / 1000
    save(project, project_path(media))
    done = [f"removed {len(fillers)} fillers"] if args.remove_fillers else []
    if args.max_pause:
        done.append(f"pauses capped at {args.max_pause} ms")
    levels = edit.frame_levels(load_audio(media))

    if args.edl:
        keep = edit.keep_ranges(edit.final_cuts(project, levels), project["duration"])
        with open(args.edl, "w", encoding="utf-8") as f:
            f.write(edit.edl(keep, media, edit.video_fps(media),
                             edit.start_timecode(media) or "00:00:00:00"))
        length, wrote = sum(b - a for a, b in keep), f"{args.edl} ({len(keep)} events)"
    else:
        dst = args.out or edit.edited_path(media)
        length = edit.export(project, media, dst, levels)
        wrote = f"{dst} and its .srt and .txt"
    print(f"{', '.join(done + [''])}{project['duration']:.1f}s -> {length:.1f}s, wrote {wrote}")


if __name__ == "__main__":
    main()
