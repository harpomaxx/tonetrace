"""Stem separation: split a mix into per-instrument WAV stems.

Two pipelines, both torch-free (numpy + onnxruntime), models auto-downloaded on
first use:

* ``demucs`` (default) -- one HT-Demucs model via the ``demucs-onnx`` package
  produces every stem, vocals included.
* ``vocals-first`` -- the MDX-Net vocal model Kim_Vocal_2 (run by our own
  :mod:`notegrabber.mdx`) first splits the mix into vocals and "band"; HT-Demucs
  (``htdemucs_6s`` by default) then splits only the band into instruments. This
  is the UVR-style workflow: the MDX model gives cleaner vocals, and Demucs does
  better on the instruments once the voice is gone.

After separation every stem is checked for real content (see
:func:`assess_stem_levels`), so near-silent bleed stems -- a piano stem on a song
without piano -- can be reported and dropped. The separated stems are plain WAV
files that can be fed straight into ``notegrabber analyze``.
"""

from __future__ import annotations

import contextlib
import math
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from .mdx import DEFAULT_OVERLAP, DEFAULT_VOCAL_MODEL, MDX_MODELS, MdxSeparator, get_mdx_model

# Model name -> the stems it produces. htdemucs / htdemucs_ft give 4 stems;
# htdemucs_6s adds guitar and piano (heavier, and Meta notes piano is weak).
SEPARATION_MODELS: dict[str, tuple[str, ...]] = {
    "htdemucs": ("drums", "bass", "other", "vocals"),
    "htdemucs_ft": ("drums", "bass", "other", "vocals"),
    "htdemucs_6s": ("drums", "bass", "other", "vocals", "guitar", "piano"),
}
DEFAULT_SEPARATION_MODEL = "htdemucs"
PrecisionName = str  # "fp16" | "fp32"

PIPELINE_DEMUCS = "demucs"
PIPELINE_VOCALS_FIRST = "vocals-first"
SEPARATION_PIPELINES: tuple[str, ...] = (PIPELINE_DEMUCS, PIPELINE_VOCALS_FIRST)
DEFAULT_PIPELINE = PIPELINE_DEMUCS
# Demucs model used when the caller does not name one, per pipeline. The
# vocals-first pipeline exists to get the instruments, so it defaults to the
# 6-stem model that adds guitar and piano.
DEFAULT_PIPELINE_MODELS = {
    PIPELINE_DEMUCS: DEFAULT_SEPARATION_MODEL,
    PIPELINE_VOCALS_FIRST: "htdemucs_6s",
}
# The vocals-first intermediate (everything but the voice). Written only on request.
BAND_STEM = "band"

# Empty-stem check. A stem's "loud level" is the 95th percentile of its
# short-frame RMS -- the level of its loud passages, so an instrument that only
# plays for one section still registers. A stem is empty when that level is
# more than ``threshold`` dB below the mix's own loud level, or below an absolute
# floor (which also covers a silent mix).
DEFAULT_EMPTY_THRESHOLD_DB = -30.0
SILENCE_FLOOR_DBFS = -60.0
LEVEL_FRAME_SECONDS = 0.1
LEVEL_PERCENTILE = 95.0

# HT-Demucs processes audio in fixed windows of this many seconds; separation
# time scales with the number of windows. Used only to show a rough ETA.
SEPARATION_CHUNK_SECONDS = 7.8

# Longer inputs are separated in segments of this many seconds so peak memory
# stays bounded by the segment length, not the whole-song length (the model
# otherwise holds full-length arrays for every stem in RAM at once, which OOMs
# long files on low-memory machines). Files at or under this length run in one
# pass. A multiple of the model chunk length keeps segment boundaries aligned.
DEFAULT_SEGMENT_SECONDS = 39.0  # 5 x SEPARATION_CHUNK_SECONDS
# Rough per-chunk compute cost and a fixed model/session warmup, for the ETA.
# These are deliberately conservative CPU estimates; the display marks the value
# as approximate ("~") because the true rate varies with hardware and load. A
# GPU is far faster, so the estimate will over-predict there (harmless).
_ETA_PER_CHUNK_SECONDS = 10.0
_ETA_OVERHEAD_SECONDS = 4.0
# Kim_Vocal_2 runs one 255-frame window (~5.9 s of audio) per model call, stepped
# by 75 % of that (~4.4 s) with the default overlap. Calibrated *relative to the
# Demucs constant above* so the two stages stay consistent whatever machine the
# absolute numbers came from: on one 4-core laptop the MDX stage took 0.9x the
# Demucs time for the same 59 s song (126 s vs 139 s), i.e.
# 10 s * 0.9 * (4.4 / 7.8) ~= 5.2 s per MDX chunk.
_MDX_STEP_SECONDS = (1.0 - DEFAULT_OVERLAP) * 1024 * 255 / 44100
_ETA_MDX_PER_CHUNK_SECONDS = 5.2

StageCallback = Callable[[str], None]


def read_audio_duration(path: Path) -> float | None:
    """Return the audio duration in seconds, or None if it cannot be read cheaply."""

    try:
        import soundfile as sf  # type: ignore[import-not-found]

        return float(sf.info(str(path)).duration)
    except Exception:
        pass

    # libsndfile cannot open every format notegrabber accepts (M4A/AAC). Fall
    # back to librosa, which reads the duration from container metadata where it
    # can and only decodes as a last resort.
    try:
        import librosa  # type: ignore[import-not-found]

        return float(librosa.get_duration(path=str(path)))
    except Exception:
        return None


def soundfile_can_decode(path: Path) -> bool:
    """Whether ``soundfile`` (libsndfile) can decode this file directly.

    demucs-onnx reads its input with ``soundfile``, which has no AAC/M4A decoder,
    so formats it cannot open have to be transcoded to WAV first.
    """

    try:
        import soundfile as sf  # type: ignore[import-not-found]

        sf.info(str(path))
        return True
    except Exception:
        return False


@contextlib.contextmanager
def decoded_to_wav(path: Path):
    """Yield a path to ``path`` in a form ``soundfile`` can read.

    Files libsndfile already handles are yielded unchanged (no copy, no
    re-encode). Anything else -- notably M4A/AAC, which ``notegrabber analyze``
    accepts via librosa but libsndfile cannot open -- is decoded to a temporary
    WAV that is removed on exit. Decoding keeps the native sample rate and
    channel layout so separation quality is unaffected; the model resamples
    internally anyway.
    """

    if soundfile_can_decode(path):
        yield path
        return

    try:
        import librosa  # type: ignore[import-not-found]
        import soundfile as sf  # type: ignore[import-not-found]
    except ModuleNotFoundError as exc:  # pragma: no cover - depends on optional environment
        raise RuntimeError(
            f"cannot decode {path.name}: libsndfile does not support this format and "
            "librosa is unavailable to convert it. Install the audio extras, or convert "
            "the file to WAV first."
        ) from exc

    try:
        audio, sample_rate = librosa.load(str(path), sr=None, mono=False)
    except Exception as exc:
        raise RuntimeError(
            f"cannot decode {path.name}: {exc}. Converting it to WAV first "
            "(for example with ffmpeg) will work."
        ) from exc

    # librosa returns (channels, frames) for stereo and (frames,) for mono;
    # soundfile writes (frames, channels).
    data = audio.T if audio.ndim > 1 else audio

    with tempfile.TemporaryDirectory() as tmp_dir:
        wav_path = Path(tmp_dir) / f"{path.stem}.wav"
        sf.write(str(wav_path), data, int(sample_rate), subtype="PCM_16")
        del data, audio
        yield wav_path


def estimate_separation_seconds(
    duration_seconds: float | None,
    *,
    pipeline: str = DEFAULT_PIPELINE,
    include_demucs: bool = True,
) -> float | None:
    """Rough estimate of how long separation will take for the given audio length.

    Based on the chunk model (``overhead + n_chunks * per_chunk``) of each stage
    that runs: the MDX vocal stage for ``vocals-first``, and the Demucs stage
    unless ``include_demucs`` is False (vocals-first asked only for vocals/band).
    Returns None when the duration is unknown. This is an approximation, not a
    guarantee.
    """

    if duration_seconds is None or duration_seconds <= 0:
        return None

    total = _ETA_OVERHEAD_SECONDS
    if pipeline == PIPELINE_VOCALS_FIRST:
        mdx_chunks = max(1, math.ceil(duration_seconds / _MDX_STEP_SECONDS) + 1)
        total += mdx_chunks * _ETA_MDX_PER_CHUNK_SECONDS
    if include_demucs or pipeline != PIPELINE_VOCALS_FIRST:
        n_chunks = max(1, math.ceil(duration_seconds / SEPARATION_CHUNK_SECONDS))
        total += n_chunks * _ETA_PER_CHUNK_SECONDS
    return total


@dataclass(frozen=True)
class StemLevel:
    """Outcome of the empty-stem check for one stem.

    ``level_db`` is the stem's loud-passage level in dBFS and ``relative_db`` that
    level relative to the input mix's; either is None when it could not be
    measured, in which case the stem is never classed as empty.
    """

    level_db: float | None
    relative_db: float | None
    empty: bool


@dataclass(frozen=True)
class SeparationResult:
    """Where the separated stems were written.

    ``stem_paths`` lists the stems that were kept. ``stem_levels`` has the
    empty-stem check for every stem produced, and ``dropped_stems`` names the
    empty ones that were removed (only when dropping was requested).
    """

    model: str
    output_dir: Path
    stem_paths: dict[str, Path]
    pipeline: str = DEFAULT_PIPELINE
    vocal_model: str | None = None
    stem_levels: dict[str, StemLevel] = field(default_factory=dict)
    dropped_stems: tuple[str, ...] = ()


def available_stems(model: str) -> tuple[str, ...]:
    """Return the stems a model produces, or raise for an unknown model."""

    try:
        return SEPARATION_MODELS[model]
    except KeyError as exc:
        known = ", ".join(sorted(SEPARATION_MODELS))
        raise ValueError(f"unknown separation model {model!r}; choose one of: {known}") from exc


def resolve_pipeline_model(pipeline: str, model: str | None) -> str:
    """Return the Demucs model a pipeline uses: ``model`` or the pipeline default."""

    if pipeline not in SEPARATION_PIPELINES:
        known = ", ".join(SEPARATION_PIPELINES)
        raise ValueError(f"unknown separation pipeline {pipeline!r}; choose one of: {known}")
    resolved = model if model is not None else DEFAULT_PIPELINE_MODELS[pipeline]
    available_stems(resolved)  # validate
    return resolved


def pipeline_stems(pipeline: str, model: str | None = None) -> tuple[str, ...]:
    """Every stem a pipeline can write, in output order.

    For ``vocals-first`` that is the MDX vocals, the Demucs instruments split from
    the band (Demucs's own residual vocal stem is discarded), and ``band``.
    """

    resolved = resolve_pipeline_model(pipeline, model)
    produced = available_stems(resolved)
    if pipeline == PIPELINE_DEMUCS:
        return produced
    instruments = tuple(s for s in produced if s != "vocals")
    return ("vocals", *instruments, BAND_STEM)


def default_pipeline_stems(pipeline: str, model: str | None = None) -> tuple[str, ...]:
    """The stems written when the caller does not choose: all but the ``band`` intermediate."""

    return tuple(s for s in pipeline_stems(pipeline, model) if s != BAND_STEM)


# --------------------------------------------------------------------------- #
# Empty-stem check
# --------------------------------------------------------------------------- #


def loud_level_db(path: Path, *, frame_seconds: float = LEVEL_FRAME_SECONDS) -> float | None:
    """Loud-passage level of an audio file in dBFS, or None if it cannot be read.

    The ``LEVEL_PERCENTILE`` percentile of the per-frame RMS (channels pooled),
    computed block by block so a whole song is never held in memory.
    """

    try:
        import numpy as np
        import soundfile as sf  # type: ignore[import-not-found]

        info = sf.info(str(path))
        frame = max(1, int(frame_seconds * info.samplerate))
        mean_squares = [
            float(np.mean(np.square(block, dtype=np.float64)))
            for block in sf.blocks(str(path), blocksize=frame, dtype="float32", always_2d=True)
            if block.shape[0] > 0
        ]
    except Exception:
        return None
    if not mean_squares:
        return None
    loud = float(np.percentile(mean_squares, LEVEL_PERCENTILE))
    return 10.0 * math.log10(max(loud, 1e-20))


def classify_stem_level(
    level_db: float | None,
    reference_db: float | None,
    *,
    threshold_db: float = DEFAULT_EMPTY_THRESHOLD_DB,
) -> StemLevel:
    """Decide whether a stem with ``level_db`` is empty next to a mix at ``reference_db``."""

    if level_db is None:
        return StemLevel(level_db=None, relative_db=None, empty=False)
    relative = level_db - reference_db if reference_db is not None else None
    empty = level_db < SILENCE_FLOOR_DBFS or (relative is not None and relative < threshold_db)
    return StemLevel(level_db=level_db, relative_db=relative, empty=empty)


def assess_stem_levels(
    stem_paths: dict[str, Path],
    reference_audio: Path,
    *,
    threshold_db: float = DEFAULT_EMPTY_THRESHOLD_DB,
) -> dict[str, StemLevel]:
    """Run the empty-stem check on every stem against the input mix."""

    reference_db = loud_level_db(reference_audio)
    return {
        name: classify_stem_level(loud_level_db(path), reference_db, threshold_db=threshold_db)
        for name, path in stem_paths.items()
    }


def _run_demucs(input_path: Path, output_dir: Path, *, model, stems, precision, verbose) -> None:
    """Invoke demucs-onnx on a whole file, redirecting its stdout chatter to stderr."""

    import demucs_onnx  # type: ignore[import-not-found]

    # demucs-onnx prints its chunk-by-chunk progress to stdout; redirect that to
    # stderr so progress and the actual result stay on separate streams (stdout
    # remains clean for scripting the stem paths).
    with contextlib.redirect_stdout(sys.stderr):
        demucs_onnx.separate(
            str(input_path),
            str(output_dir),
            model=model,
            stems=list(stems) if stems is not None else None,
            precision=precision,
            verbose=verbose,
            progress=verbose,
            output_format="wav",
        )


def _separate_in_segments(
    input_audio: Path,
    output_dir: Path,
    stem_names: Sequence[str],
    *,
    model,
    stems,
    precision,
    verbose,
    segment_seconds: float,
) -> None:
    """Separate a long file segment by segment to keep peak memory bounded.

    Reads the input in fixed-length blocks, separates each block on its own, and
    streams the resulting stems straight to the final output WAVs. Never holds
    more than one segment of audio (input + stems) in memory, so total memory is
    independent of the song length.
    """

    import soundfile as sf  # type: ignore[import-not-found]

    info = sf.info(str(input_audio))
    sample_rate = info.samplerate
    seg_frames = max(1, int(segment_seconds * sample_rate))

    # Open one streaming writer per stem for the whole output.
    writers: dict[str, object] = {}
    for name in stem_names:
        writers[name] = sf.SoundFile(
            str(output_dir / f"{name}.wav"),
            mode="w",
            samplerate=sample_rate,
            channels=2,
            subtype="PCM_16",
        )

    try:
        with sf.SoundFile(str(input_audio)) as reader:
            total = len(reader)
            done = 0
            seg_index = 0
            n_segments = max(1, math.ceil(total / seg_frames))
            while done < total:
                block = reader.read(frames=seg_frames, dtype="float32", always_2d=True)
                if block.shape[0] == 0:
                    break
                seg_index += 1
                if verbose:
                    print(f"  segment {seg_index}/{n_segments}…", file=sys.stderr, flush=True)
                with tempfile.TemporaryDirectory() as seg_dir_str:
                    seg_dir = Path(seg_dir_str)
                    seg_in = seg_dir / "segment.wav"
                    # Ensure stereo input for the model.
                    if block.shape[1] == 1:
                        block = block.repeat(2, axis=1)
                    sf.write(str(seg_in), block, sample_rate, subtype="PCM_16")
                    del block
                    seg_out = seg_dir / "out"
                    seg_out.mkdir()
                    _run_demucs(seg_in, seg_out, model=model, stems=stems, precision=precision, verbose=False)
                    for name in stem_names:
                        stem_wav = seg_out / f"{name}.wav"
                        data, _sr = sf.read(str(stem_wav), dtype="float32", always_2d=True)
                        writers[name].write(data)
                        del data
                done += seg_frames
    finally:
        for writer in writers.values():
            writer.close()


def _demucs_stage(
    input_audio: Path,
    output_dir: Path,
    names: Sequence[str],
    *,
    model: str,
    stems: Sequence[str] | None,
    precision: PrecisionName,
    verbose: bool,
    segment_seconds: float | None,
) -> None:
    """Run Demucs on a soundfile-decodable file, segmenting long inputs."""

    duration = read_audio_duration(input_audio)
    use_segments = segment_seconds is not None and duration is not None and duration > segment_seconds
    if use_segments:
        _separate_in_segments(
            input_audio,
            output_dir,
            names,
            model=model,
            stems=stems,
            precision=precision,
            verbose=verbose,
            segment_seconds=segment_seconds,
        )
    else:
        _run_demucs(input_audio, output_dir, model=model, stems=stems, precision=precision, verbose=verbose)


def _require_demucs() -> None:
    try:
        import demucs_onnx  # noqa: F401  # type: ignore[import-not-found]
    except ModuleNotFoundError as exc:  # pragma: no cover - depends on optional environment
        raise RuntimeError(
            "Stem separation requires the optional separation dependencies; install with "
            "`python3 -m pip install -e '.[separate]'`."
        ) from exc


def _make_vocal_separator(vocal_model: str, *, verbose: bool) -> MdxSeparator:
    """Download (once) and load the MDX vocal model. Patched out in tests."""

    from .mdx import ensure_mdx_model

    spec = get_mdx_model(vocal_model)
    return MdxSeparator(spec, ensure_mdx_model(spec, verbose=verbose))


def _write_stereo_wav(path: Path, audio, sample_rate: int, *, subtype: str = "PCM_16") -> None:
    """Write a ``(2, samples)`` array; integer formats are clipped to full scale first."""

    import numpy as np
    import soundfile as sf  # type: ignore[import-not-found]

    data = np.asarray(audio, dtype=np.float32).T
    if subtype.startswith("PCM"):
        data = np.clip(data, -1.0, 1.0)
    sf.write(str(path), data, sample_rate, subtype=subtype)


def _vocals_first_stage(
    input_audio: Path,
    output_dir: Path,
    wanted: Sequence[str],
    *,
    model: str,
    vocal_model: str,
    precision: PrecisionName,
    verbose: bool,
    segment_seconds: float | None,
    on_stage: StageCallback | None,
) -> None:
    """MDX vocals/band split, then Demucs on the band for the instrument stems."""

    from .mdx import load_stereo

    instruments = [s for s in wanted if s not in ("vocals", BAND_STEM)]
    separator = _make_vocal_separator(vocal_model, verbose=verbose)
    sample_rate = separator.spec.sample_rate

    def report_chunk(done: int, total: int) -> None:
        if on_stage is not None:
            on_stage(f"vocals ({vocal_model}) {done}/{total}")
        if verbose:
            print(f"\r  vocals ({vocal_model}): chunk {done}/{total}", end="", file=sys.stderr, flush=True)

    if on_stage is not None:
        on_stage(f"vocals ({vocal_model})")
    mix = load_stereo(input_audio, sample_rate)
    vocals, band = separator.separate(mix, progress=report_chunk)
    del mix
    if verbose:
        print("", file=sys.stderr)

    if "vocals" in wanted:
        _write_stereo_wav(output_dir / "vocals.wav", vocals, sample_rate)
    del vocals

    with tempfile.TemporaryDirectory() as tmp_dir:
        if BAND_STEM in wanted:
            band_path = output_dir / f"{BAND_STEM}.wav"
            _write_stereo_wav(band_path, band, sample_rate)
        else:
            # Internal hand-off to Demucs: float, so the band is never clipped.
            band_path = Path(tmp_dir) / f"{BAND_STEM}.wav"
            if instruments:
                _write_stereo_wav(band_path, band, sample_rate, subtype="FLOAT")
        del band

        if instruments:
            if on_stage is not None:
                on_stage(f"instruments ({model})")
            _demucs_stage(
                band_path,
                output_dir,
                instruments,
                model=model,
                stems=instruments,
                precision=precision,
                verbose=verbose,
                segment_seconds=segment_seconds,
            )


def separate_stems(
    input_audio: Path,
    output_dir: Path,
    *,
    model: str | None = None,
    stems: Sequence[str] | None = None,
    precision: PrecisionName = "fp16",
    verbose: bool = False,
    segment_seconds: float | None = DEFAULT_SEGMENT_SECONDS,
    pipeline: str = DEFAULT_PIPELINE,
    vocal_model: str = DEFAULT_VOCAL_MODEL,
    drop_empty: bool = False,
    empty_threshold_db: float = DEFAULT_EMPTY_THRESHOLD_DB,
    on_stage: StageCallback | None = None,
) -> SeparationResult:
    """Separate ``input_audio`` into stems written under ``output_dir``.

    ``pipeline`` is ``"demucs"`` (one HT-Demucs model for every stem) or
    ``"vocals-first"`` (MDX ``vocal_model`` for vocals/band, then Demucs on the
    band). ``model`` is the Demucs model; ``None`` picks the pipeline default
    (``htdemucs`` / ``htdemucs_6s``).

    ``stems`` optionally restricts the output to a subset (e.g. ``["vocals"]``);
    ``None`` writes every stem the pipeline produces except the vocals-first
    ``band`` intermediate. With vocals-first, asking only for ``vocals``/``band``
    skips Demucs entirely. ``precision`` chooses fp16 (smaller/faster download)
    or fp32 Demucs weights. ``verbose`` shows progress on stderr; ``on_stage`` is
    called with a short description as each stage (and MDX chunk) starts.

    ``segment_seconds`` bounds peak memory: inputs longer than this are separated
    by Demucs in segments of that length and streamed to disk, so a full-length
    song does not have to fit in RAM all at once (which otherwise OOM-kills the
    process on low-memory machines). Pass ``None`` to force a single whole-file pass.

    Every stem gets the empty-stem check (``result.stem_levels``); with
    ``drop_empty`` the empty ones are deleted and left out of ``stem_paths``.
    """

    resolved_model = resolve_pipeline_model(pipeline, model)
    produced = pipeline_stems(pipeline, resolved_model)
    if stems is not None:
        unknown = [s for s in stems if s not in produced]
        if unknown:
            label = resolved_model if pipeline == PIPELINE_DEMUCS else f"{pipeline} ({resolved_model})"
            raise ValueError(
                f"model {label!r} does not produce stem(s) {unknown}; it produces: {', '.join(produced)}"
            )
    wanted = list(stems) if stems is not None else list(default_pipeline_stems(pipeline, resolved_model))
    if pipeline == PIPELINE_VOCALS_FIRST:
        get_mdx_model(vocal_model)  # validate before any work

    needs_demucs = pipeline == PIPELINE_DEMUCS or any(s not in ("vocals", BAND_STEM) for s in wanted)
    if needs_demucs:
        _require_demucs()  # fail before the (slow) vocal stage, not after it

    if not input_audio.exists():
        raise FileNotFoundError(f"input audio not found: {input_audio}")
    output_dir.mkdir(parents=True, exist_ok=True)

    # Decode formats libsndfile cannot open (M4A/AAC and friends) to a temporary
    # WAV first. This also has to wrap the duration probe: an undecodable file
    # reports no duration, which would silently skip segmenting and put a
    # full-length song back in RAM in one piece.
    if verbose and not soundfile_can_decode(input_audio):
        print(f"  decoding {input_audio.name} to WAV…", file=sys.stderr, flush=True)

    with decoded_to_wav(input_audio) as decoded_audio:
        if pipeline == PIPELINE_DEMUCS:
            if on_stage is not None:
                on_stage(f"stems ({resolved_model})")
            _demucs_stage(
                decoded_audio,
                output_dir,
                wanted,
                model=resolved_model,
                stems=stems,
                precision=precision,
                verbose=verbose,
                segment_seconds=segment_seconds,
            )
        else:
            _vocals_first_stage(
                decoded_audio,
                output_dir,
                wanted,
                model=resolved_model,
                vocal_model=vocal_model,
                precision=precision,
                verbose=verbose,
                segment_seconds=segment_seconds,
                on_stage=on_stage,
            )

        written = {name: output_dir / f"{name}.wav" for name in wanted}
        if on_stage is not None:
            on_stage("checking for empty stems")
        levels = assess_stem_levels(written, decoded_audio, threshold_db=empty_threshold_db)

    dropped: list[str] = []
    if drop_empty:
        for name, level in levels.items():
            if level.empty:
                written[name].unlink(missing_ok=True)
                dropped.append(name)
    kept = {name: path for name, path in written.items() if name not in dropped}

    return SeparationResult(
        model=resolved_model,
        output_dir=output_dir,
        stem_paths=kept,
        pipeline=pipeline,
        vocal_model=vocal_model if pipeline == PIPELINE_VOCALS_FIRST else None,
        stem_levels=levels,
        dropped_stems=tuple(dropped),
    )
