"""Torch-free MDX-Net vocal separation (numpy + onnxruntime).

MDX-Net models from Ultimate Vocal Remover (UVR) are published as plain ONNX
graphs that map a stereo complex spectrogram chunk to the spectrogram of one
source. Everything around the graph -- STFT framing, chunking, overlap-add and
deriving the complementary stem -- lives in UVR / ``audio-separator`` Python
code that depends on PyTorch. This module reimplements that wrapper with numpy
so the project can keep its ONNX-only install.

The inference follows ``audio-separator``'s ``MDXSeparator`` (the non
"match-mix" path, denoise off), which is UVR's MDX path:

* resample to 44.1 kHz stereo;
* pad with ``n_fft // 2`` zeros in front, split into ``hop * (dim_t - 1)``-sample
  chunks stepped by ``(1 - overlap) * chunk`` and weighted by a Hann window;
* per chunk: centred, reflect-padded STFT (periodic Hann, ``n_fft``/``hop``),
  keep the first ``dim_f`` bins as ``[L.re, L.im, R.re, R.im]`` channels, zero
  the lowest 3 bins, run the model, inverse-STFT back to audio;
* overlap-add, divide by the summed windows, trim the padding;
* secondary stem = mix - primary * ``compensate``.

Verified against ``audio-separator`` 0.49.1 (PyTorch 2.16 CPU) on a 20 s vocal excerpt:
both stems correlate at 1.000000 and match to 63 dB (vocals) / 84 dB (band)
SDR after a single gain -- float rounding. The gain is the one deliberate
difference: ``audio-separator`` peak-normalises every output file to 0.9 on
write, while here the input gain is undone exactly, so the stems stay at the
mix's scale and ``primary + secondary`` reconstructs the mix. That matters for
the empty-stem check, which compares stem levels against the mix.
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

try:  # numpy is optional for the package; only the numeric paths below need it.
    import numpy as np
except ModuleNotFoundError:  # pragma: no cover - depends on optional environment
    np = None  # type: ignore[assignment]

UVR_MODEL_REPO = "https://github.com/TRvlvr/model_repo/releases/download/all_public_uvr_models"


@dataclass(frozen=True)
class MdxModelSpec:
    """Download location and inference parameters of one MDX-Net ONNX model.

    The parameters come from UVR's ``model_data.json``, keyed there by the MD5 of
    the model file's last 10 000 KiB (``uvr_hash``) -- recorded so the mapping can
    be re-checked against upstream.
    """

    name: str
    filename: str
    url: str
    sha256: str
    uvr_hash: str
    n_fft: int
    dim_f: int
    dim_t: int  # frames per chunk (UVR stores the exponent: 2 ** mdx_dim_t_set)
    compensate: float
    primary_stem: str
    secondary_stem: str
    hop_length: int = 1024
    sample_rate: int = 44100


MDX_MODELS: dict[str, MdxModelSpec] = {
    "Kim_Vocal_2": MdxModelSpec(
        name="Kim_Vocal_2",
        filename="Kim_Vocal_2.onnx",
        url=f"{UVR_MODEL_REPO}/Kim_Vocal_2.onnx",
        sha256="ce74ef3b6a6024ce44211a07be9cf8bc6d87728cc852a68ab34eb8e58cde9c8b",
        uvr_hash="970b3f9492014d18fefeedfe4773cb42",
        n_fft=7680,
        dim_f=3072,
        dim_t=256,
        compensate=1.009,
        primary_stem="vocals",
        secondary_stem="band",
    ),
}
DEFAULT_VOCAL_MODEL = "Kim_Vocal_2"

# audio-separator defaults for MDX models.
DEFAULT_OVERLAP = 0.25
# Peak-normalise the input to at most this before inference (audio-separator's
# normalization_threshold); the gain is undone on the output.
NORMALIZATION_PEAK = 0.9
# The model zeroes the lowest STFT bins (DC rumble) before inference.
ZEROED_LOW_BINS = 3

ProgressCallback = Callable[[int, int], None]


def get_mdx_model(name: str) -> MdxModelSpec:
    """Return the spec for ``name`` or raise ``ValueError`` listing known models."""

    try:
        return MDX_MODELS[name]
    except KeyError as exc:
        known = ", ".join(sorted(MDX_MODELS))
        raise ValueError(f"unknown vocal model {name!r}; choose one of: {known}") from exc


# --------------------------------------------------------------------------- #
# Model download / cache
# --------------------------------------------------------------------------- #


def model_cache_dir() -> Path:
    """Directory MDX models are cached in.

    ``NOTEGRABBER_MODEL_DIR`` overrides it; otherwise ``$XDG_CACHE_HOME`` (or
    ``~/.cache``) ``/notegrabber/models``.
    """

    override = os.environ.get("NOTEGRABBER_MODEL_DIR")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "notegrabber" / "models"


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def ensure_mdx_model(
    spec: MdxModelSpec,
    *,
    cache_dir: Path | None = None,
    verbose: bool = False,
    opener: Callable[[str], Any] = urllib.request.urlopen,
) -> Path:
    """Return a local path to ``spec``'s ONNX file, downloading it once if needed.

    The download goes to a temporary file in the cache directory and is only
    moved into place after its SHA-256 matches, so an interrupted or corrupted
    download never masquerades as a valid model. A cached file that fails the
    check is replaced.
    """

    directory = cache_dir if cache_dir is not None else model_cache_dir()
    target = directory / spec.filename
    if target.exists() and _sha256_of(target) == spec.sha256:
        return target

    directory.mkdir(parents=True, exist_ok=True)
    if verbose:
        print(f"  downloading {spec.name} model (one-time) from {spec.url}…", file=sys.stderr, flush=True)

    fd, tmp_name = tempfile.mkstemp(prefix=f".{spec.filename}.", suffix=".part", dir=directory)
    tmp_path = Path(tmp_name)
    try:
        digest = hashlib.sha256()
        with os.fdopen(fd, "wb") as out, opener(spec.url) as response:
            for block in iter(lambda: response.read(1 << 20), b""):
                out.write(block)
                digest.update(block)
        if digest.hexdigest() != spec.sha256:
            raise RuntimeError(
                f"downloaded {spec.filename} failed its integrity check "
                f"(sha256 {digest.hexdigest()}, expected {spec.sha256})"
            )
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


# --------------------------------------------------------------------------- #
# STFT (numpy equivalent of torch.stft / torch.istft as used by UVR)
# --------------------------------------------------------------------------- #


def periodic_hann(n: int) -> np.ndarray:
    """Periodic Hann window, as ``torch.hann_window(n, periodic=True)``."""

    return (0.5 - 0.5 * np.cos(2.0 * np.pi * np.arange(n) / n)).astype(np.float32)


def mdx_stft(wave: np.ndarray, n_fft: int, hop: int, dim_f: int) -> np.ndarray:
    """Stereo audio ``(batch, 2, samples)`` -> model input ``(batch, 4, dim_f, frames)``.

    Centred STFT with reflect padding and a periodic Hann window (torch defaults),
    real and imaginary parts interleaved per channel: ``[L.re, L.im, R.re, R.im]``.
    """

    batch, channels, samples = wave.shape
    flat = wave.reshape(batch * channels, samples)
    pad = n_fft // 2
    padded = np.pad(flat, ((0, 0), (pad, pad)), mode="reflect")
    frames = np.lib.stride_tricks.sliding_window_view(padded, n_fft, axis=-1)[:, ::hop]
    spectrum = np.fft.rfft(frames * periodic_hann(n_fft), axis=-1)[..., :dim_f]  # (bc, T, F)
    spectrum = spectrum.transpose(0, 2, 1)  # (bc, F, T)
    stacked = np.stack([spectrum.real, spectrum.imag], axis=1)  # (bc, 2, F, T)
    return stacked.reshape(batch, channels * 2, dim_f, -1).astype(np.float32)


def mdx_istft(spec: np.ndarray, n_fft: int, hop: int) -> np.ndarray:
    """Model output ``(batch, 4, dim_f, frames)`` -> stereo audio ``(batch, 2, hop * (frames - 1))``.

    Zero-fills the bins above ``dim_f``, then inverts like ``torch.istft(center=True)``:
    windowed overlap-add normalised by the summed squared window, with the
    ``n_fft // 2`` centring pad trimmed from both ends.
    """

    batch, channels2, dim_f, n_frames = spec.shape
    channels = channels2 // 2
    pairs = spec.reshape(batch * channels, 2, dim_f, n_frames)
    full = np.zeros((batch * channels, n_fft // 2 + 1, n_frames), dtype=np.complex64)
    full[:, :dim_f, :] = pairs[:, 0] + 1j * pairs[:, 1]

    window = periodic_hann(n_fft)
    frames = np.fft.irfft(full.transpose(0, 2, 1), n=n_fft, axis=-1).astype(np.float32) * window

    out_len = n_fft + hop * (n_frames - 1)
    signal = np.zeros((batch * channels, out_len), dtype=np.float32)
    envelope = np.zeros(out_len, dtype=np.float32)
    window_sq = window * window
    for t in range(n_frames):
        start = t * hop
        signal[:, start : start + n_fft] += frames[:, t]
        envelope[start : start + n_fft] += window_sq
    signal /= np.where(envelope > 1e-11, envelope, 1.0)

    trim = n_fft // 2
    return signal[:, trim : out_len - trim].reshape(batch, channels, -1)


# --------------------------------------------------------------------------- #
# Separator
# --------------------------------------------------------------------------- #


def _create_session(model_path: Path):
    try:
        import onnxruntime as ort  # type: ignore[import-not-found]
    except ModuleNotFoundError as exc:  # pragma: no cover - depends on optional environment
        raise RuntimeError(
            "MDX vocal separation requires onnxruntime; install with "
            "`python3 -m pip install -e '.[separate]'`."
        ) from exc

    options = ort.SessionOptions()
    options.log_severity_level = 3
    # ORT's memory-pattern planner and CPU arena pre-reserve for the 1x4x3072x256
    # activations: peak RSS measured 2.55 GB with both on vs 1.29 GB with both
    # off, at the same speed (~7-9 s per chunk on a 4-core laptop). This runs on
    # 8 GB machines, so take the lower footprint.
    options.enable_mem_pattern = False
    options.enable_cpu_mem_arena = False
    return ort.InferenceSession(str(model_path), sess_options=options, providers=["CPUExecutionProvider"])


class MdxSeparator:
    """Run one MDX-Net model over a whole stereo signal.

    ``session`` can be any object with ONNX Runtime's ``run(None, {name: x})``
    interface (and optionally ``get_inputs()``); tests inject a fake one.
    """

    def __init__(
        self,
        spec: MdxModelSpec,
        model_path: Path | None = None,
        *,
        overlap: float = DEFAULT_OVERLAP,
        session: Any = None,
    ) -> None:
        if not 0.0 <= overlap < 1.0:
            raise ValueError(f"overlap must be in [0, 1), got {overlap}")
        if session is None:
            if model_path is None:
                raise ValueError("either model_path or session is required")
            session = _create_session(model_path)
        self.spec = spec
        self.overlap = overlap
        self.session = session
        try:
            self.input_name = session.get_inputs()[0].name
        except Exception:
            self.input_name = "input"

        self.trim = spec.n_fft // 2
        self.chunk_size = spec.hop_length * (spec.dim_t - 1)
        self.gen_size = self.chunk_size - 2 * self.trim
        self.step = max(1, int((1.0 - overlap) * self.chunk_size))

    def chunk_count(self, n_samples: int) -> int:
        """How many model runs ``demix`` performs for a signal of this length."""

        total = self._padded_length(n_samples)
        return (total + self.step - 1) // self.step

    def _padded_length(self, n_samples: int) -> int:
        pad = self.gen_size + self.trim - (n_samples % self.gen_size)
        return self.trim + n_samples + pad

    def _run_model(self, chunk: np.ndarray) -> np.ndarray:
        spec = mdx_stft(chunk[None], self.spec.n_fft, self.spec.hop_length, self.spec.dim_f)
        spec[:, :, :ZEROED_LOW_BINS, :] = 0.0
        predicted = self.session.run(None, {self.input_name: spec})[0]
        return mdx_istft(np.asarray(predicted, dtype=np.float32), self.spec.n_fft, self.spec.hop_length)[0]

    def demix(self, mix: np.ndarray, progress: ProgressCallback | None = None) -> np.ndarray:
        """Return the primary source for a ``(2, samples)`` mix at the model's sample rate."""

        if mix.ndim != 2 or mix.shape[0] != 2:
            raise ValueError(f"expected a (2, samples) stereo signal, got shape {mix.shape}")
        n_samples = mix.shape[1]
        total_len = self._padded_length(n_samples)
        mixture = np.zeros((2, total_len), dtype=np.float32)
        mixture[:, self.trim : self.trim + n_samples] = mix

        result = np.zeros((2, total_len), dtype=np.float32)
        divider = np.zeros((2, total_len), dtype=np.float32)
        total_chunks = (total_len + self.step - 1) // self.step

        for index, start in enumerate(range(0, total_len, self.step), start=1):
            end = min(start + self.chunk_size, total_len)
            actual = end - start
            chunk = np.zeros((2, self.chunk_size), dtype=np.float32)
            chunk[:, :actual] = mixture[:, start:end]

            separated = self._run_model(chunk)
            if self.overlap > 0:
                window = np.hanning(actual).astype(np.float32)
                result[:, start:end] += separated[:, :actual] * window
                divider[:, start:end] += window
            else:
                result[:, start:end] += separated[:, :actual]
                divider[:, start:end] += 1.0
            if progress is not None:
                progress(index, total_chunks)

        source = np.divide(result, divider, out=np.zeros_like(result), where=divider > 0)
        return source[:, self.trim : self.trim + n_samples]

    def separate(
        self, mix: np.ndarray, progress: ProgressCallback | None = None
    ) -> tuple[np.ndarray, np.ndarray]:
        """Split a ``(2, samples)`` mix into ``(primary, secondary)`` at the input's scale."""

        mix = np.asarray(mix, dtype=np.float32)
        peak = float(np.max(np.abs(mix))) if mix.size else 0.0
        gain = NORMALIZATION_PEAK / peak if peak > NORMALIZATION_PEAK else 1.0
        primary = self.demix(mix * gain, progress=progress) / gain
        secondary = mix - primary * self.spec.compensate
        return primary, secondary


def load_stereo(path: Path, sample_rate: int) -> np.ndarray:
    """Decode a soundfile-readable ``path`` to a float32 ``(2, samples)`` array at ``sample_rate``.

    Uses ``soundfile`` + ``soxr`` -- both already dependencies of ``demucs-onnx``,
    so the ``[separate]`` extra needs nothing more (soxr "HQ" is also librosa's
    default resampler). Callers decode M4A & co. to WAV first. Mono is duplicated
    to both channels; more than two channels keeps the first two.
    """

    import soundfile as sf  # type: ignore[import-not-found]

    data, source_rate = sf.read(str(path), dtype="float32", always_2d=True)  # (frames, channels)
    if source_rate != sample_rate:
        import soxr  # type: ignore[import-not-found]

        data = soxr.resample(data, source_rate, sample_rate, quality="HQ")
    if data.shape[1] == 1:
        data = np.repeat(data, 2, axis=1)
    elif data.shape[1] > 2:
        data = data[:, :2]
    return np.ascontiguousarray(data.T, dtype=np.float32)
