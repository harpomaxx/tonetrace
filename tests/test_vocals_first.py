"""Vocals-first separation pipeline and the empty-stem check (issue #93).

Both models are faked: the MDX vocal stage is replaced via
``separator._make_vocal_separator`` and ``demucs_onnx`` by a module that records
its call, so nothing is downloaded and the tests run in seconds.
"""

from __future__ import annotations

import io
import sys
import types
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
sf = pytest.importorskip("soundfile")

from notegrabber import cli, separator  # noqa: E402
from notegrabber.mdx import MDX_MODELS  # noqa: E402
from notegrabber.separator import (  # noqa: E402
    DEFAULT_EMPTY_THRESHOLD_DB,
    SEPARATION_MODELS,
    SILENCE_FLOOR_DBFS,
    assess_stem_levels,
    classify_stem_level,
    default_pipeline_stems,
    estimate_separation_seconds,
    loud_level_db,
    pipeline_stems,
    resolve_pipeline_model,
    separate_stems,
)

SR = 8000


def _tone(seconds: float, amplitude: float, sr: int = SR) -> np.ndarray:
    t = np.arange(int(seconds * sr)) / sr
    tone = (amplitude * np.sin(2 * np.pi * 220.0 * t)).astype(np.float32)
    return np.stack([tone, tone], axis=1)  # (frames, 2) for soundfile


def _write(path: Path, data: np.ndarray, sr: int = SR) -> Path:
    sf.write(str(path), data, sr, subtype="FLOAT")
    return path


class FakeVocalSeparator:
    """Splits the mix 30 % vocals / 70 % band, like a perfectly linear model."""

    def __init__(self) -> None:
        self.spec = MDX_MODELS["Kim_Vocal_2"]
        self.calls = 0

    def separate(self, mix, progress=None):
        self.calls += 1
        if progress is not None:
            progress(1, 1)
        return 0.3 * mix, 0.7 * mix


def _install_fake_vocal_stage(monkeypatch) -> FakeVocalSeparator:
    fake = FakeVocalSeparator()
    monkeypatch.setattr(separator, "_make_vocal_separator", lambda name, verbose: fake)
    return fake


def _install_fake_demucs(monkeypatch, recorder: dict, *, levels: dict[str, float] | None = None) -> None:
    """Fake demucs: records the call; each stem is the input scaled by ``levels``."""

    fake = types.ModuleType("demucs_onnx")

    def separate(input_path, output_dir, *, model, stems, precision, verbose, progress, output_format):
        data, sr = sf.read(str(input_path), dtype="float32", always_2d=True)
        recorder.setdefault("calls", []).append(
            dict(input=Path(input_path), model=model, stems=stems,
                 subtype=sf.info(str(input_path)).subtype, input_peak=float(np.abs(data).max()))
        )
        names = stems if stems is not None else list(SEPARATION_MODELS[model])
        for name in names:
            gain = (levels or {}).get(name, 0.5)
            sf.write(str(Path(output_dir) / f"{name}.wav"), data * gain, sr, subtype="PCM_16")
        return {}

    fake.separate = separate  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "demucs_onnx", fake)


@pytest.fixture
def song(tmp_path) -> Path:
    return _write(tmp_path / "song.wav", _tone(2.0, 0.5))


# --------------------------------------------------------------------------- #
# Pipeline / stem bookkeeping
# --------------------------------------------------------------------------- #


def test_vocals_first_stems_use_mdx_vocals_and_demucs_instruments() -> None:
    assert resolve_pipeline_model("vocals-first", None) == "htdemucs_6s"
    assert resolve_pipeline_model("demucs", None) == "htdemucs"
    # Demucs's own residual vocal stem is not offered; band is, but only on request.
    assert pipeline_stems("vocals-first") == ("vocals", "drums", "bass", "other", "guitar", "piano", "band")
    assert default_pipeline_stems("vocals-first") == ("vocals", "drums", "bass", "other", "guitar", "piano")
    assert pipeline_stems("vocals-first", "htdemucs") == ("vocals", "drums", "bass", "other", "band")
    assert pipeline_stems("demucs") == SEPARATION_MODELS["htdemucs"]


def test_unknown_pipeline_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown separation pipeline"):
        resolve_pipeline_model("magic", None)


def test_vocals_first_runs_demucs_on_the_band_not_the_mix(monkeypatch, song, tmp_path) -> None:
    vocal_stage = _install_fake_vocal_stage(monkeypatch)
    recorder: dict = {}
    _install_fake_demucs(monkeypatch, recorder)
    out = tmp_path / "stems"

    result = separate_stems(song, out, pipeline="vocals-first")

    assert vocal_stage.calls == 1
    (call,) = recorder["calls"]
    assert call["model"] == "htdemucs_6s"
    # Demucs is asked only for instruments -- never for its own vocal stem.
    assert call["stems"] == ["drums", "bass", "other", "guitar", "piano"]
    # It is fed the band (70 % of a 0.5-peak tone), as an unclipped float WAV.
    assert call["input_peak"] == pytest.approx(0.35, abs=1e-3)
    assert call["subtype"] == "FLOAT"
    assert call["input"].parent != out

    assert list(result.stem_paths) == ["vocals", "drums", "bass", "other", "guitar", "piano"]
    assert result.pipeline == "vocals-first" and result.vocal_model == "Kim_Vocal_2"
    assert not (out / "band.wav").exists()
    vocals, sr = sf.read(str(out / "vocals.wav"), dtype="float32", always_2d=True)
    assert sr == MDX_MODELS["Kim_Vocal_2"].sample_rate  # MDX works at 44.1 kHz
    assert np.abs(vocals).max() == pytest.approx(0.15, abs=2e-3)


def test_band_is_written_when_requested(monkeypatch, song, tmp_path) -> None:
    _install_fake_vocal_stage(monkeypatch)
    recorder: dict = {}
    _install_fake_demucs(monkeypatch, recorder)

    result = separate_stems(song, tmp_path / "stems", pipeline="vocals-first", stems=["band", "bass"])

    assert list(result.stem_paths) == ["band", "bass"]
    assert result.stem_paths["band"].exists()
    # The written band is what Demucs separated.
    assert recorder["calls"][0]["input"] == result.stem_paths["band"]


def test_vocals_only_skips_demucs_entirely(monkeypatch, song, tmp_path) -> None:
    _install_fake_vocal_stage(monkeypatch)
    # demucs_onnx not installed: must not matter when no instrument is wanted.
    monkeypatch.setitem(sys.modules, "demucs_onnx", None)

    result = separate_stems(song, tmp_path / "stems", pipeline="vocals-first", stems=["vocals"])

    assert list(result.stem_paths) == ["vocals"]


def test_missing_demucs_fails_before_the_slow_vocal_stage(monkeypatch, song, tmp_path) -> None:
    vocal_stage = _install_fake_vocal_stage(monkeypatch)
    monkeypatch.setitem(sys.modules, "demucs_onnx", None)

    with pytest.raises(RuntimeError, match=r"\.\[separate\]"):
        separate_stems(song, tmp_path / "stems", pipeline="vocals-first")

    assert vocal_stage.calls == 0


def test_vocals_first_rejects_stems_its_demucs_model_lacks(monkeypatch, song, tmp_path) -> None:
    _install_fake_vocal_stage(monkeypatch)
    _install_fake_demucs(monkeypatch, {})
    with pytest.raises(ValueError, match="does not produce stem"):
        separate_stems(song, tmp_path / "stems", pipeline="vocals-first", model="htdemucs", stems=["guitar"])


def test_band_is_not_a_demucs_pipeline_stem(monkeypatch, song, tmp_path) -> None:
    _install_fake_demucs(monkeypatch, {})
    with pytest.raises(ValueError, match="does not produce stem"):
        separate_stems(song, tmp_path / "stems", stems=["band"])


def test_unknown_vocal_model_is_rejected_before_work(monkeypatch, song, tmp_path) -> None:
    vocal_stage = _install_fake_vocal_stage(monkeypatch)
    _install_fake_demucs(monkeypatch, {})
    with pytest.raises(ValueError, match="unknown vocal model"):
        separate_stems(song, tmp_path / "stems", pipeline="vocals-first", vocal_model="nope")
    assert vocal_stage.calls == 0


def test_eta_accounts_for_the_vocal_stage() -> None:
    demucs_only = estimate_separation_seconds(60.0)
    both = estimate_separation_seconds(60.0, pipeline="vocals-first")
    vocals_only = estimate_separation_seconds(60.0, pipeline="vocals-first", include_demucs=False)
    assert demucs_only is not None and both is not None and vocals_only is not None
    assert both > demucs_only
    assert both > vocals_only
    assert estimate_separation_seconds(None, pipeline="vocals-first") is None


# --------------------------------------------------------------------------- #
# Empty-stem check
# --------------------------------------------------------------------------- #


def test_loud_level_of_a_full_scale_sine(tmp_path) -> None:
    # A sine of amplitude A has RMS A/sqrt(2): 0.5 -> -9.03 dBFS.
    level = loud_level_db(_write(tmp_path / "tone.wav", _tone(1.0, 0.5)))
    assert level == pytest.approx(20 * np.log10(0.5 / np.sqrt(2)), abs=0.1)


def test_loud_level_is_none_for_unreadable_audio(tmp_path) -> None:
    bogus = tmp_path / "bogus.wav"
    bogus.write_bytes(b"RIFFfake")
    assert loud_level_db(bogus) is None
    assert loud_level_db(tmp_path / "missing.wav") is None


def test_an_instrument_playing_one_section_is_not_empty(tmp_path) -> None:
    """Loud-passage level, not average: a part that plays 20 % of the song counts."""

    data = np.zeros((SR * 10, 2), dtype=np.float32)
    data[: SR * 2] = _tone(2.0, 0.5)
    sparse = _write(tmp_path / "solo.wav", data)
    mix = _write(tmp_path / "mix.wav", _tone(10.0, 0.5))

    levels = assess_stem_levels({"guitar": sparse}, mix)

    assert levels["guitar"].empty is False
    assert levels["guitar"].relative_db == pytest.approx(0.0, abs=0.5)


def test_classification_rules() -> None:
    threshold = DEFAULT_EMPTY_THRESHOLD_DB
    # Unmeasurable stems are never called empty (and so never deleted).
    assert classify_stem_level(None, -10.0).empty is False
    # Relative rule.
    assert classify_stem_level(-10.0 + threshold - 1, -10.0).empty is True
    assert classify_stem_level(-10.0 + threshold + 1, -10.0).empty is False
    # Absolute floor, which also covers a silent mix.
    assert classify_stem_level(SILENCE_FLOOR_DBFS - 1, None).empty is True
    assert classify_stem_level(SILENCE_FLOOR_DBFS - 1, SILENCE_FLOOR_DBFS - 1).empty is True
    # A custom threshold is honoured.
    assert classify_stem_level(-35.0, -10.0, threshold_db=-40.0).empty is False


def test_empty_stems_are_flagged_and_dropped_on_request(monkeypatch, song, tmp_path) -> None:
    recorder: dict = {}
    # drums is pure bleed (-46 dB), vocals digital silence, bass/other real content.
    _install_fake_demucs(monkeypatch, recorder, levels={"drums": 0.005, "bass": 0.6, "other": 0.2, "vocals": 0.0})

    kept = separate_stems(song, tmp_path / "keep", model="htdemucs")
    assert set(kept.stem_paths) == {"drums", "bass", "other", "vocals"}  # library default keeps
    assert {n for n, lv in kept.stem_levels.items() if lv.empty} == {"drums", "vocals"}
    assert kept.dropped_stems == ()

    dropped = separate_stems(song, tmp_path / "drop", model="htdemucs", drop_empty=True)
    assert set(dropped.stem_paths) == {"bass", "other"}
    assert set(dropped.dropped_stems) == {"drums", "vocals"}
    assert not (tmp_path / "drop" / "drums.wav").exists()
    assert (tmp_path / "drop" / "bass.wav").exists()
    # The level report still covers the dropped stems.
    assert dropped.stem_levels["drums"].relative_db == pytest.approx(20 * np.log10(0.005), abs=0.5)


def test_empty_check_uses_the_vocals_first_outputs(monkeypatch, song, tmp_path) -> None:
    _install_fake_vocal_stage(monkeypatch)
    _install_fake_demucs(monkeypatch, {}, levels={"piano": 0.0001})

    result = separate_stems(song, tmp_path / "stems", pipeline="vocals-first", drop_empty=True)

    assert result.dropped_stems == ("piano",)
    assert "vocals" in result.stem_paths  # 30 % of the mix, about -10 dB: real content


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _capture_separate(monkeypatch) -> dict:
    captured: dict = {}

    def fake_separate(input_audio, output_dir, **kwargs):
        captured.update(kwargs)
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / "vocals.wav"
        path.write_bytes(b"x")
        return separator.SeparationResult(
            model=kwargs["model"], output_dir=output_dir, stem_paths={"vocals": path},
            pipeline=kwargs["pipeline"],
            stem_levels={
                "vocals": separator.StemLevel(-12.0, -3.0, False),
                "piano": separator.StemLevel(-50.0, -41.0, True),
            },
            dropped_stems=("piano",),
        )

    monkeypatch.setattr(cli, "separate_stems", fake_separate)
    return captured


def test_cli_vocals_first_defaults(monkeypatch, song, tmp_path, capsys) -> None:
    captured = _capture_separate(monkeypatch)

    code = cli.main(["separate", str(song), "--out-dir", str(tmp_path / "o"), "--pipeline", "vocals-first"])

    assert code == 0
    assert captured["pipeline"] == "vocals-first"
    assert captured["model"] == "htdemucs_6s"
    assert captured["vocal_model"] == "Kim_Vocal_2"
    assert captured["drop_empty"] is True  # the CLI drops empty stems by default
    assert captured["empty_threshold_db"] == DEFAULT_EMPTY_THRESHOLD_DB
    out, err = capsys.readouterr()
    assert out.strip().splitlines() == [str(tmp_path / "o" / "vocals.wav")]  # kept stems only
    assert "Kim_Vocal_2 → htdemucs_6s" in err
    assert "piano" in err and "removed" in err


def test_cli_keep_empty_and_threshold(monkeypatch, song, tmp_path) -> None:
    captured = _capture_separate(monkeypatch)

    cli.main([
        "separate", str(song), "--out-dir", str(tmp_path / "o"),
        "--keep-empty", "--empty-threshold-db", "40", "--quiet",
    ])

    assert captured["drop_empty"] is False
    assert captured["empty_threshold_db"] == -40.0  # a positive value means "below the mix"
    assert captured["pipeline"] == "demucs" and captured["model"] == "htdemucs"


def test_spinner_label_can_follow_the_stage() -> None:
    stages = iter(["stage one", "stage two"])
    label = {"text": "start"}

    def work():
        label["text"] = next(stages)
        return "done"

    assert cli._run_with_spinner(work, label=lambda: label["text"], stream=io.StringIO()) == "done"
