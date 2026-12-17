"""Command-line entry point for notegrabber."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .analyzer import (
    BASIC_PITCH_FRAME_THRESHOLD,
    BASIC_PITCH_MIN_DURATION_SECONDS,
    BASIC_PITCH_ONSET_THRESHOLD,
    CQT_THRESHOLD,
    analyze_wav_to_midi,
    wav_duration_seconds,
)
from .separator import (
    BAND_STEM,
    DEFAULT_EMPTY_THRESHOLD_DB,
    DEFAULT_PIPELINE,
    DEFAULT_PIPELINE_MODELS,
    DEFAULT_SEGMENT_SECONDS,
    DEFAULT_VOCAL_MODEL,
    MDX_MODELS,
    PIPELINE_VOCALS_FIRST,
    SEPARATION_MODELS,
    SEPARATION_PIPELINES,
    estimate_separation_seconds,
    read_audio_duration,
    resolve_pipeline_model,
    separate_stems,
)

# Above this input duration the quadratic 'simple' backend is refused without
# --force (it takes minutes on real audio and grows with duration squared).
SIMPLE_BACKEND_MAX_SECONDS = 5.0


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI parser."""

    parser = argparse.ArgumentParser(prog="notegrabber", description="Baseline WAV-to-MIDI transcription CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    analyze_parser = subparsers.add_parser(
        "analyze",
        help="analyze an input WAV audio file and write a MIDI file",
        description="Analyze an input audio WAV file and write detected notes to a MIDI file.",
    )
    analyze_parser.add_argument("input_audio", type=Path, help="input audio WAV file")
    analyze_parser.add_argument("--out", required=True, type=Path, help="output MIDI file path")
    analyze_parser.add_argument("--heatmap", type=Path, help="optional output heatmap JSON file path")
    analyze_parser.add_argument(
        "--backend",
        choices=("simple", "cqt", "basic-pitch"),
        default="simple",
        help="analysis backend to use: simple deterministic DSP, CQT/librosa, or Spotify Basic Pitch ML (default: simple)",
    )
    analyze_parser.add_argument(
        "--force",
        action="store_true",
        help="run the quadratic 'simple' backend even on long audio (>5s); it can take minutes",
    )
    add_analysis_tuning_arguments(analyze_parser)
    analyze_parser.set_defaults(handler=_handle_analyze)

    gui_parser = subparsers.add_parser(
        "gui",
        help="launch the native Qt standalone GUI",
        description="Launch the native PySide6 standalone app. Install GUI dependencies with `python3 -m pip install -e '.[gui]'`.",
    )
    gui_parser.add_argument("audio", nargs="?", type=Path, help="optional audio file to open on startup")
    gui_parser.add_argument(
        "--backend",
        choices=("basic-pitch", "cqt", "simple"),
        default="basic-pitch",
        help="initial analysis backend (default: basic-pitch)",
    )
    gui_parser.add_argument("--no-render-midi", action="store_true", help="do not render MIDI previews with TiMidity++")
    gui_parser.set_defaults(handler=_handle_gui)

    separate_parser = subparsers.add_parser(
        "separate",
        help="split a mix into per-instrument stem WAVs (vocals/drums/bass/other)",
        description=(
            "Separate an audio file into stems (ONNX, no PyTorch). The default 'demucs' "
            "pipeline runs one HT-Demucs model for every stem; 'vocals-first' splits the "
            "vocals off with the MDX-Net model Kim_Vocal_2 and then runs HT-Demucs "
            "(htdemucs_6s) on the remaining band, which gives cleaner vocals and "
            "instruments. Near-silent stems are reported and removed. Each stem is a WAV "
            "you can transcribe with `notegrabber analyze`. Install with "
            "`python3 -m pip install -e '.[separate]'`."
        ),
    )
    separate_parser.add_argument("input_audio", type=Path, help="input audio file to separate")
    separate_parser.add_argument("--out-dir", required=True, type=Path, help="output directory for the stem WAV files")
    separate_parser.add_argument(
        "--pipeline",
        choices=SEPARATION_PIPELINES,
        default=DEFAULT_PIPELINE,
        help=(
            f"separation pipeline (default: {DEFAULT_PIPELINE}); '{PIPELINE_VOCALS_FIRST}' runs the "
            "MDX vocal model first, then Demucs on the band"
        ),
    )
    separate_parser.add_argument(
        "--model",
        choices=tuple(SEPARATION_MODELS),
        default=None,
        help=(
            "HT-Demucs model (default: "
            + ", ".join(f"{m} for {p}" for p, m in DEFAULT_PIPELINE_MODELS.items())
            + "); htdemucs_6s adds guitar/piano but is heavier"
        ),
    )
    separate_parser.add_argument(
        "--vocal-model",
        choices=tuple(MDX_MODELS),
        default=DEFAULT_VOCAL_MODEL,
        help=f"MDX-Net vocal model for the {PIPELINE_VOCALS_FIRST} pipeline (default: {DEFAULT_VOCAL_MODEL})",
    )
    separate_parser.add_argument(
        "--stems",
        help=(
            "comma-separated subset of stems to write (default: all stems the pipeline produces; "
            f"with {PIPELINE_VOCALS_FIRST}, add '{BAND_STEM}' to also keep the vocal-free mix)"
        ),
    )
    separate_parser.add_argument(
        "--keep-empty",
        action="store_true",
        help="keep stems the empty-stem check flags as near-silent (default: remove them)",
    )
    separate_parser.add_argument(
        "--empty-threshold-db",
        type=float,
        default=DEFAULT_EMPTY_THRESHOLD_DB,
        help=(
            "a stem counts as empty when its loud passages are more than this many dB below "
            f"the mix's (default: {DEFAULT_EMPTY_THRESHOLD_DB:g}); lower it to keep quieter stems"
        ),
    )
    separate_parser.add_argument(
        "--precision",
        choices=("fp16", "fp32"),
        default="fp16",
        help="model weight precision; fp16 is smaller/faster to download (default: fp16)",
    )
    separate_parser.add_argument(
        "--segment",
        type=float,
        default=DEFAULT_SEGMENT_SECONDS,
        help=(
            "process long files in segments of this many seconds to bound memory "
            f"(default: {DEFAULT_SEGMENT_SECONDS:g}); use a smaller value on low-RAM "
            "machines, or 0 to force a single whole-file pass"
        ),
    )
    separate_parser.add_argument(
        "--quiet",
        action="store_true",
        help="hide the progress display (shown by default; separation is roughly real-time on CPU)",
    )
    separate_parser.set_defaults(handler=_handle_separate)

    return parser


def add_analysis_tuning_arguments(parser: argparse.ArgumentParser) -> None:
    """Add backend tuning flags for the analyze command."""

    parser.add_argument(
        "--threshold",
        type=float,
        default=CQT_THRESHOLD,
        help=f"CQT note extraction activation threshold (default: {CQT_THRESHOLD})",
    )
    parser.add_argument(
        "--onset-threshold",
        type=float,
        default=BASIC_PITCH_ONSET_THRESHOLD,
        help=f"Basic Pitch onset threshold (default: {BASIC_PITCH_ONSET_THRESHOLD})",
    )
    parser.add_argument(
        "--frame-threshold",
        type=float,
        default=BASIC_PITCH_FRAME_THRESHOLD,
        help=f"Basic Pitch frame threshold (default: {BASIC_PITCH_FRAME_THRESHOLD})",
    )
    parser.add_argument(
        "--min-duration",
        type=float,
        default=BASIC_PITCH_MIN_DURATION_SECONDS,
        help=f"minimum extracted note duration in seconds for CQT/Basic Pitch (default: {BASIC_PITCH_MIN_DURATION_SECONDS})",
    )


def _handle_analyze(args: argparse.Namespace) -> int:
    input_audio: Path = args.input_audio
    output_midi: Path = args.out
    output_heatmap: Path | None = args.heatmap
    backend: str = args.backend

    if not input_audio.exists():
        print(f"notegrabber: input audio not found: {input_audio}", file=sys.stderr)
        return 2
    if not input_audio.is_file():
        print(f"notegrabber: input audio is not a file: {input_audio}", file=sys.stderr)
        return 2

    # The 'simple' backend is a quadratic pure-Python Goertzel correlation meant
    # for tiny deterministic fixtures; on real audio it takes minutes and grows
    # with the square of duration. Refuse it on long input unless --force.
    if backend == "simple" and not args.force:
        duration = wav_duration_seconds(input_audio)
        if duration > SIMPLE_BACKEND_MAX_SECONDS:
            print(
                f"notegrabber: the 'simple' backend is a fixture-only baseline and is very slow on "
                f"real audio ({duration:.0f}s input would take minutes). Use --backend cqt or "
                f"--backend basic-pitch, or pass --force to run 'simple' anyway.",
                file=sys.stderr,
            )
            return 2

    try:
        notes = analyze_wav_to_midi(
            input_audio,
            output_midi,
            heatmap_path=output_heatmap,
            backend=backend,
            threshold=args.threshold,
            onset_threshold=args.onset_threshold,
            frame_threshold=args.frame_threshold,
            min_duration_seconds=args.min_duration,
        )
    except Exception as exc:  # argparse-style CLI: report failure without a traceback.
        print(f"notegrabber: analyze failed: {exc}", file=sys.stderr)
        return 1

    print(f"wrote {output_midi} ({len(notes)} note{'s' if len(notes) != 1 else ''})")
    return 0


# Small emoji icons per stem, purely for a friendlier separation summary.
_STEM_ICONS = {
    "vocals": "🎤",
    "drums": "🥁",
    "bass": "🎸",
    "guitar": "🎸",
    "piano": "🎹",
    "other": "🎶",
}


def _run_with_spinner(work, *, label, stream, eta_seconds: float | None = None) -> object:
    """Run ``work()`` on a thread while animating a spinner + elapsed timer.

    ``label`` is a string, or a zero-argument callable re-read every frame so the
    work can report which stage it is in.

    When ``eta_seconds`` is given, the spinner shows ``elapsed / ~eta`` and, if
    the run overruns the estimate, switches to a ``finishing…`` note. Returns the
    work's result, or re-raises its exception. Falls back to a quiet wait when the
    stream is not an interactive TTY (e.g. piped to a file).
    """

    import threading
    import time

    box: dict = {}

    def runner() -> None:
        try:
            box["result"] = work()
        except BaseException as exc:  # capture to re-raise on the main thread
            box["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)
    is_tty = hasattr(stream, "isatty") and stream.isatty()

    start = time.monotonic()
    if not is_tty:
        # No animation when piped/redirected; the caller's header already says
        # what is running, so just wait quietly.
        thread.start()
        thread.join()
    else:
        frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
        thread.start()
        i = 0
        max_len = 0
        while thread.is_alive():
            elapsed = time.monotonic() - start
            if eta_seconds is None:
                timing = f"{elapsed:5.1f}s"
            elif elapsed <= eta_seconds:
                timing = f"{elapsed:5.1f}s / ~{eta_seconds:.0f}s"
            else:
                timing = f"{elapsed:5.1f}s / ~{eta_seconds:.0f}s (finishing…)"
            text = label() if callable(label) else label
            line = f"  {frames[i % len(frames)]}  {text}   {timing}"
            max_len = max(max_len, len(line))
            # Pad over the remains of a longer previous line (stage labels vary).
            print(f"\r{line.ljust(max_len)}", end="", file=stream, flush=True)
            i += 1
            thread.join(timeout=0.1)
        # Clear the spinner line.
        print("\r" + " " * max_len + "\r", end="", file=stream, flush=True)

    if "error" in box:
        raise box["error"]
    return box.get("result")


def _handle_separate(args: argparse.Namespace) -> int:
    input_audio: Path = args.input_audio
    if not input_audio.exists():
        print(f"notegrabber: input audio not found: {input_audio}", file=sys.stderr)
        return 2
    if not input_audio.is_file():
        print(f"notegrabber: input audio is not a file: {input_audio}", file=sys.stderr)
        return 2

    stems = [s.strip() for s in args.stems.split(",") if s.strip()] if args.stems else None
    import time as _time

    # --segment 0 forces a single whole-file pass; otherwise segment long files.
    segment_seconds = args.segment if args.segment and args.segment > 0 else None
    # The threshold is a level *below* the mix; accept "30" as well as "-30".
    threshold_db = -abs(args.empty_threshold_db)
    try:
        model = resolve_pipeline_model(args.pipeline, args.model)
    except ValueError as exc:
        print(f"notegrabber: {exc}", file=sys.stderr)
        return 2

    stage = {"label": f"separating {input_audio.name}"}

    def _on_stage(text: str) -> None:
        stage["label"] = f"separating {input_audio.name}  ·  {text}"

    def _work():
        # Keep the library quiet; we render our own progress.
        return separate_stems(
            input_audio,
            args.out_dir,
            model=model,
            stems=stems,
            precision=args.precision,
            verbose=False,
            segment_seconds=segment_seconds,
            pipeline=args.pipeline,
            vocal_model=args.vocal_model,
            drop_empty=not args.keep_empty,
            empty_threshold_db=threshold_db,
            on_stage=_on_stage,
        )

    include_demucs = stems is None or any(s not in ("vocals", BAND_STEM) for s in stems)
    eta = estimate_separation_seconds(
        read_audio_duration(input_audio), pipeline=args.pipeline, include_demucs=include_demucs
    )
    if args.pipeline == PIPELINE_VOCALS_FIRST:
        description = f"{args.vocal_model} → {model}" if include_demucs else args.vocal_model
    else:
        description = model
    started = _time.monotonic()
    try:
        if args.quiet:
            result = _work()
        else:
            eta_note = f"  ·  est. ~{eta:.0f}s" if eta is not None else ""
            print(f"\n  Separating {input_audio.name}  ·  {description}  ·  CPU{eta_note}", file=sys.stderr)
            result = _run_with_spinner(
                _work,
                label=lambda: stage["label"],
                stream=sys.stderr,
                eta_seconds=eta,
            )
    except Exception as exc:  # argparse-style CLI: report failure without a traceback.
        print(f"notegrabber: separate failed: {exc}", file=sys.stderr)
        return 1

    elapsed = _time.monotonic() - started
    count = len(result.stem_paths)
    if not args.quiet:
        print(f"  ✓ Done in {elapsed:.1f}s  ·  {count} stem{'s' if count != 1 else ''}  →  {result.output_dir}", file=sys.stderr)
        for name, path in result.stem_paths.items():
            print(f"      {_STEM_ICONS.get(name, '·')}  {name:<7} {path.name}{_level_note(result, name)}", file=sys.stderr)
        for name in result.dropped_stems:
            print(
                f"      ✗  {name:<7} empty{_level_note(result, name)}, removed (--keep-empty keeps it)",
                file=sys.stderr,
            )
        for name, level in result.stem_levels.items():
            if level.empty and name in result.stem_paths:
                print(f"      !  {name:<7} looks empty (kept by --keep-empty)", file=sys.stderr)
        print("", file=sys.stderr)
    # Machine-readable result on stdout (one path per line) for scripting.
    for path in result.stem_paths.values():
        print(path)
    return 0


def _level_note(result, name: str) -> str:
    """`` (-12 dB vs mix)`` for the separation summary, or ``""`` when unmeasured."""

    level = result.stem_levels.get(name)
    if level is None or level.relative_db is None:
        return ""
    return f"  ({level.relative_db:+.0f} dB vs mix)"


def _handle_gui(args: argparse.Namespace) -> int:
    try:
        from .gui.app import run_gui
    except Exception as exc:
        print(f"notegrabber: GUI startup failed: {exc}", file=sys.stderr)
        return 1
    return run_gui(audio=args.audio, backend=args.backend, render_midi=not args.no_render_midi)


def main(argv: list[str] | None = None) -> int:
    """Run the notegrabber CLI."""

    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
