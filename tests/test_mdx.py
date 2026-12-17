"""Tests for the torch-free MDX-Net runner (issue #93).

The real Kim_Vocal_2 graph is never loaded here: inference goes through a fake
ONNX session, so these tests pin the numpy wrapper around the model -- STFT
framing, chunk overlap-add, gain handling, stem derivation and the cached
download -- rather than the network's output.
"""

from __future__ import annotations

import hashlib
import io
from dataclasses import replace
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

from notegrabber import mdx  # noqa: E402
from notegrabber.mdx import (  # noqa: E402
    MDX_MODELS,
    MdxSeparator,
    ensure_mdx_model,
    get_mdx_model,
    mdx_istft,
    mdx_stft,
    model_cache_dir,
    periodic_hann,
)

KIM = MDX_MODELS["Kim_Vocal_2"]
SR = KIM.sample_rate


class _Input:
    def __init__(self, name: str) -> None:
        self.name = name


class FakeSession:
    """Stands in for an ORT session: echoes its input (an identity 'model')."""

    def __init__(self, input_name: str = "input", factor: float = 1.0) -> None:
        self.input_name = input_name
        self.factor = factor
        self.calls: list[np.ndarray] = []

    def get_inputs(self):
        return [_Input(self.input_name)]

    def run(self, _outputs, feeds):
        (x,) = feeds.values()
        assert list(feeds) == [self.input_name]
        self.calls.append(x)
        return [x * self.factor]


def _sine(seconds: float, freq: float = 440.0, amplitude: float = 0.5) -> np.ndarray:
    """A stereo tone with 0.1 s fades.

    The fades keep it in band: a tone switched on abruptly has a broadband click
    at each end, part of which falls in the bins the pipeline zeroes or drops.
    """

    n = int(seconds * SR)
    t = np.arange(n) / SR
    tone = amplitude * np.sin(2 * np.pi * freq * t)
    fade = min(n // 2, int(0.1 * SR))
    ramp = np.hanning(2 * fade)
    tone[:fade] *= ramp[:fade]
    tone[n - fade :] *= ramp[fade:]
    tone = tone.astype(np.float32)
    return np.stack([tone, 0.5 * tone])


# --------------------------------------------------------------------------- #
# Model table
# --------------------------------------------------------------------------- #


def test_kim_vocal_2_parameters_match_uvr_model_data() -> None:
    """Pinned to UVR's model_data.json entry for this file's hash."""

    assert KIM.uvr_hash == "970b3f9492014d18fefeedfe4773cb42"
    assert (KIM.n_fft, KIM.dim_f, KIM.dim_t, KIM.hop_length) == (7680, 3072, 256, 1024)
    assert KIM.compensate == pytest.approx(1.009)
    assert (KIM.primary_stem, KIM.secondary_stem) == ("vocals", "band")
    assert KIM.url.endswith("/all_public_uvr_models/Kim_Vocal_2.onnx")
    assert len(KIM.sha256) == 64


def test_get_mdx_model_rejects_unknown_name() -> None:
    assert get_mdx_model("Kim_Vocal_2") is KIM
    with pytest.raises(ValueError, match="unknown vocal model"):
        get_mdx_model("nope")


# --------------------------------------------------------------------------- #
# STFT
# --------------------------------------------------------------------------- #


def test_periodic_hann_matches_torch_definition() -> None:
    window = periodic_hann(8)
    expected = 0.5 - 0.5 * np.cos(2 * np.pi * np.arange(8) / 8)
    np.testing.assert_allclose(window, expected, atol=1e-7)
    assert window[0] == 0.0 and window[-1] != 0.0  # periodic, not symmetric


def test_stft_layout_and_values_match_librosa() -> None:
    librosa = pytest.importorskip("librosa")
    rng = np.random.default_rng(0)
    chunk = KIM.hop_length * (KIM.dim_t - 1)
    wave = (0.1 * rng.standard_normal((1, 2, chunk))).astype(np.float32)

    spec = mdx_stft(wave, KIM.n_fft, KIM.hop_length, KIM.dim_f)

    # The model's fixed input shape: [L.re, L.im, R.re, R.im] x dim_f x dim_t.
    assert spec.shape == (1, 4, KIM.dim_f, KIM.dim_t)
    for channel in (0, 1):
        ref = librosa.stft(
            wave[0, channel], n_fft=KIM.n_fft, hop_length=KIM.hop_length,
            window="hann", center=True, pad_mode="reflect",
        )[: KIM.dim_f]
        np.testing.assert_allclose(spec[0, 2 * channel], ref.real, atol=1e-4)
        np.testing.assert_allclose(spec[0, 2 * channel + 1], ref.imag, atol=1e-4)


def test_istft_inverts_full_band_stft() -> None:
    rng = np.random.default_rng(1)
    chunk = KIM.hop_length * (KIM.dim_t - 1)
    wave = (0.1 * rng.standard_normal((2, 2, chunk))).astype(np.float32)

    spec = mdx_stft(wave, KIM.n_fft, KIM.hop_length, KIM.n_fft // 2 + 1)
    back = mdx_istft(spec, KIM.n_fft, KIM.hop_length)

    # torch.istft(center=True) without `length` returns hop * (frames - 1) samples.
    assert back.shape == wave.shape
    np.testing.assert_allclose(back, wave, atol=1e-5)


# --------------------------------------------------------------------------- #
# Separator
# --------------------------------------------------------------------------- #


def test_identity_model_reconstructs_in_band_audio() -> None:
    """With an echoing model the chunked pipeline must hand back the input.

    A 440 Hz tone sits between the zeroed low bins (<17 Hz) and dim_f (~17.6 kHz),
    so any loss here would come from chunking, windowing or overlap-add. Three
    seconds over several chunk boundaries (chunks are ~5.9 s, step ~4.4 s) at a
    length that is not a multiple of anything exercises the padding and the
    short last chunk.
    """

    mix = _sine(13.3)
    separator = MdxSeparator(KIM, session=FakeSession())

    primary = separator.demix(mix)

    assert primary.shape == mix.shape
    np.testing.assert_allclose(primary, mix, atol=2e-3)
    assert len(separator.session.calls) == separator.chunk_count(mix.shape[1]) > 2


def test_secondary_stem_is_mix_minus_compensated_primary() -> None:
    mix = _sine(2.0)
    separator = MdxSeparator(KIM, session=FakeSession(factor=0.25))

    primary, secondary = separator.separate(mix)

    np.testing.assert_allclose(secondary, mix - primary * KIM.compensate, atol=1e-6)
    np.testing.assert_allclose(primary, 0.25 * mix, atol=2e-3)


def test_input_gain_is_undone_so_stems_keep_the_mix_scale() -> None:
    """A hot mix is normalised for inference, and the gain is reversed exactly.

    audio-separator multiplies by the original peak instead, which is only right
    when the peak equals its normalisation target; this pins the exact undo.
    """

    loud = _sine(2.0, amplitude=1.8)  # peak above the 0.9 normalisation target
    session = FakeSession()
    primary, _ = MdxSeparator(KIM, session=session).separate(loud)

    np.testing.assert_allclose(primary, loud, atol=5e-3)

    # ...while the model itself saw the mix normalised to a 0.9 peak.
    reference = FakeSession()
    MdxSeparator(KIM, session=reference).demix(loud * (mdx.NORMALIZATION_PEAK / 1.8))
    for seen, expected in zip(session.calls, reference.calls, strict=True):
        np.testing.assert_allclose(seen, expected, rtol=1e-5, atol=1e-4)


def test_lowest_bins_are_zeroed_before_inference() -> None:
    mix = _sine(1.0, freq=8.0)  # energy right in the lowest bins
    session = FakeSession()
    MdxSeparator(KIM, session=session).demix(mix)

    for spec in session.calls:
        assert spec.shape == (1, 4, KIM.dim_f, KIM.dim_t)
        assert spec.dtype == np.float32
        assert not np.any(spec[:, :, : mdx.ZEROED_LOW_BINS, :])


def test_progress_reports_every_chunk() -> None:
    mix = _sine(10.0)
    separator = MdxSeparator(KIM, session=FakeSession())
    seen: list[tuple[int, int]] = []

    separator.demix(mix, progress=lambda done, total: seen.append((done, total)))

    total = separator.chunk_count(mix.shape[1])
    assert seen == [(i, total) for i in range(1, total + 1)]


def test_session_input_name_is_respected() -> None:
    session = FakeSession(input_name="spec_in")
    MdxSeparator(KIM, session=session).demix(_sine(0.5))
    assert session.calls


def test_rejects_non_stereo_input() -> None:
    separator = MdxSeparator(KIM, session=FakeSession())
    with pytest.raises(ValueError, match="stereo"):
        separator.demix(np.zeros((1, 1000), dtype=np.float32))


def test_rejects_bad_overlap_and_missing_model() -> None:
    with pytest.raises(ValueError, match="overlap"):
        MdxSeparator(KIM, session=FakeSession(), overlap=1.0)
    with pytest.raises(ValueError, match="model_path or session"):
        MdxSeparator(KIM)


# --------------------------------------------------------------------------- #
# Download / cache
# --------------------------------------------------------------------------- #


def _spec_for(payload: bytes):
    return replace(KIM, filename="tiny.onnx", sha256=hashlib.sha256(payload).hexdigest())


class _Opener:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.urls: list[str] = []

    def __call__(self, url: str):
        self.urls.append(url)
        return io.BytesIO(self.payload)


def test_model_is_downloaded_once_and_verified(tmp_path) -> None:
    payload = b"onnx-bytes" * 1000
    spec = _spec_for(payload)
    opener = _Opener(payload)

    first = ensure_mdx_model(spec, cache_dir=tmp_path, opener=opener)
    second = ensure_mdx_model(spec, cache_dir=tmp_path, opener=opener)

    assert first == second == tmp_path / "tiny.onnx"
    assert first.read_bytes() == payload
    assert opener.urls == [spec.url]  # cached the second time


def test_corrupt_download_is_rejected_and_leaves_nothing_behind(tmp_path) -> None:
    spec = _spec_for(b"the real model")

    with pytest.raises(RuntimeError, match="integrity check"):
        ensure_mdx_model(spec, cache_dir=tmp_path, opener=_Opener(b"truncated"))

    assert list(tmp_path.iterdir()) == []


def test_corrupt_cached_model_is_replaced(tmp_path) -> None:
    payload = b"the real model"
    spec = _spec_for(payload)
    (tmp_path / "tiny.onnx").write_bytes(b"half a model")
    opener = _Opener(payload)

    path = ensure_mdx_model(spec, cache_dir=tmp_path, opener=opener)

    assert path.read_bytes() == payload
    assert len(opener.urls) == 1


def test_model_cache_dir_honours_overrides(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("NOTEGRABBER_MODEL_DIR", str(tmp_path / "models"))
    assert model_cache_dir() == tmp_path / "models"

    monkeypatch.delenv("NOTEGRABBER_MODEL_DIR")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert model_cache_dir() == tmp_path / "xdg" / "notegrabber" / "models"


def test_load_stereo_upmixes_mono(tmp_path) -> None:
    sf = pytest.importorskip("soundfile")
    mono = np.linspace(-0.5, 0.5, SR // 10, dtype=np.float32)
    path = tmp_path / "mono.wav"
    sf.write(str(path), mono, SR, subtype="FLOAT")

    audio = mdx.load_stereo(Path(path), SR)

    assert audio.shape == (2, mono.size)
    assert audio.dtype == np.float32 and audio.flags["C_CONTIGUOUS"]
    np.testing.assert_allclose(audio[0], mono)
    np.testing.assert_allclose(audio[1], mono)


def test_load_stereo_resamples_to_the_model_rate(tmp_path) -> None:
    """The model only works at 44.1 kHz; other rates are resampled, keeping pitch."""

    sf = pytest.importorskip("soundfile")
    pytest.importorskip("soxr")
    rate = 8000
    t = np.arange(rate) / rate
    tone = (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    path = tmp_path / "low.wav"
    sf.write(str(path), np.stack([tone, -tone], axis=1), rate, subtype="FLOAT")

    audio = mdx.load_stereo(Path(path), SR)

    assert audio.shape == (2, SR)  # one second at 44.1 kHz
    np.testing.assert_allclose(audio[0], -audio[1], atol=1e-6)  # channels kept apart
    spectrum = np.abs(np.fft.rfft(audio[0]))
    assert np.argmax(spectrum) == pytest.approx(440, abs=1)  # 1 Hz bins over 1 s
